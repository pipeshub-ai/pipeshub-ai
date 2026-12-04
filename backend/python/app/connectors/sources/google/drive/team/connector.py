import asyncio
import contextlib
import hashlib
import json
import logging
import secrets
import uuid
from enum import Enum
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from logging import Logger
from typing import TYPE_CHECKING, AsyncGenerator, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error
from googleapiclient.http import MediaIoBaseDownload

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    CollectionNames,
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
)
from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    PERMISSION_HIERARCHY,
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.registry.auth_builder import AuthType
from app.connectors.core.registry.connector_builder import (
    AuthBuilder,
    AuthField,
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO
from app.connectors.core.registry.types import FileContentValidationRule, ValidationRuleType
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
from app.connectors.sources.google.common.apps import GoogleDriveTeamApp
from app.connectors.sources.google.common.directory_listing import partial_directory_reason
from app.connectors.core.base.source_metadata import (
    HELD_DRIVE_METADATA,
    DriveMetadata,
    apply_source_metadata,
    held_metadata,
    source_metadata,
)
from app.connectors.sources.google.common.drive_file_fields import (
    DRIVE_STREAM_FILE_GET_FIELDS,
    DRIVE_WORKSPACE_FILE_GET_FIELDS,
    DRIVE_WORKSPACE_SYNC_CHANGES_LIST_FIELDS,
    DRIVE_WORKSPACE_SYNC_FILE_RESOURCE_FIELDS,
    DRIVE_WORKSPACE_SYNC_FILES_LIST_FIELDS,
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
from app.connectors.sources.google.drive.utils import drive_full_sync_reconciler
from app.connectors.sources.google.drive.utils.drive_full_sync_reconciler import (
    FullSyncLedger,
    delete_shared_drive_records,
    incomplete_run_error,
    keep_failed_items_linked,
    reconcile_unseen_records,
)
from app.connectors.sources.google.drive.utils.drive_pagination import DrivePageWalk, iter_drive_pages
from app.connectors.sources.google.drive.utils.drive_mime import (
    DriveNativeKind,
    classify_drive_mime,
    download_filename,
    drive_content_changed,
    export_extension_for,
    export_mime_for,
    is_not_exportable,
    resolve_extension,
)
from app.connectors.sources.google.drive.utils.drive_shortcuts import (
    is_shortcut_mime,
    materialize_drive_shortcuts,
    shortcut_target,
)
from app.connectors.sources.google.common.connector_google_exceptions import (
    GoogleDriveError,
)
from app.connectors.sources.google.drive.utils.checkpoint_hold import MAX_HELD_RUNS, hold_again, released
from app.connectors.sources.google.drive.utils.drive_run_report import (
    DriveRunReport,
    message_for_connection_failure,
)
from app.connectors.sources.google.drive.utils.folder_removal import remove_folder_confirming_contents
from app.connectors.sources.google.drive.utils.native_revisions import native_content_changed
from app.connectors.sources.google.common.impersonation import (
    MAX_IMPERSONATION_CANDIDATES,
    get_impersonation_candidates,
    is_delegation_error,
    resolve_explicit_user,
)
from app.connectors.sources.google.drive.team.user_status import UserStatusTracker, is_active_account
from app.connectors.sources.google.drive.team.drive_access import (
    DrivePermissionBatch,
    grants_to_store,
    is_drive_organizer,
    item_inherits_parent,
    permission_is_direct,
)
from app.connectors.sources.google.drive.utils.folder_filter_utils import (
    APP_WIDE_403_REASONS,
    QUOTA_403_REASONS,
    drive_error_reasons,
    ANCESTOR_FETCH_CONCURRENCY,
    HELD_FILTER_FOLDERS,
    HELD_REMOVED_CHANGES,
    MAX_UNRECOGNISED_403_RUNS,
    PLACEHOLDER_SWEEP_SAFETY_MAX,
    FolderFailureRuns,
    SharedFolderWalkHolds,
    build_tracked_folder_ids,
    fetch_ancestor_metadata,
    fetch_folder_children,
    has_entered_scope,
    has_exited_scope,
    is_directory_refusal_403,
    is_permission_denied_403,
    is_retryable_403,
    is_unrecognised_403,
    pass_folder_filter,
    settle_ancestor_level,
    adopt_shortcut_seed_target,
    probe_can_list_children,
    seeds_with_new_parent,
    static_data_source_provider,
    sharing_refused,
)
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    User,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.sources.client.google.google import GoogleClient
from app.sources.client.utils.utils import merge_scopes
from app.sources.external.google.admin.admin import GoogleAdminDataSource
from app.sources.external.google.drive.drive import GoogleDriveDataSource
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    map_source_status,
    not_downloadable,
    to_stream_error,
)
from app.utils.pdf_stream_conversion import libreoffice_to_pdf, safe_conversion_input
from app.utils.temp_sweep import CONVERSION_PREFIX, owned_mkdtemp, remove_owned
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import get_epoch_timestamp_in_ms, parse_timestamp

if TYPE_CHECKING:
    from app.connectors.core.thread_pool import ThreadPoolLease

# Maximum concurrent borrows from the shared connector thread pool.
_DRIVE_TEAM_MAX_CONCURRENCY = 4

# Bytes fetched per MediaIoBaseDownload.next_chunk() call. The library default is
# 100 MB, which buffers a whole slice in memory before any of it reaches the
# client and keeps one executor thread busy for that entire transfer.
_DRIVE_DOWNLOAD_CHUNK_SIZE = 4 * 1024 * 1024

# Org-wide, not per user: the folder filter's scope is settled once per run for everyone.
FOLDER_FILTER_SYNC_POINT_KEY = "folder_filter"
# The sync filters every stored record was last checked against, so a filter change
# removes what it now leaves out once, not on every run.
FILTER_CLEANUP_SYNC_POINT_KEY = "filter_cleanup"
# Shared drives this connector has synced, kept so a drive deleted from Workspace can be removed.
SYNCED_SHARED_DRIVES_SYNC_POINT_KEY = "synced_shared_drives"
# Shared drives users reach that the admin listing lacks (another organization's), with the users who reach them.
FOREIGN_SHARED_DRIVES_SYNC_POINT_KEY = "foreign_shared_drives"
# Tells a foreign drive's group from an own drive's in the graph: an own drive that was deleted answers 404 too.
FOREIGN_SHARED_DRIVE_DESCRIPTION = "Shared Drive of another organization"
FOREIGN_LIMITED_SUBTREES_SYNC_POINT_KEY = "foreign_limited_subtrees"
FOREIGN_DRIVE_PAGE_SIZE = 500
DRIVE_RESTRICTIONS_SYNC_POINT_PREFIX = "shared_drive_restrictions_"
# Stored beside the member groups' digests: the drive's direct members, whom a members-only drive's grants depend on.
DRIVE_DIRECT_MEMBERS_MARK = "drive-members"
# On a user's shared drive sync point whose token a relist dropped: the changes that token would still have reported
# are lost, so once that user's listing of the drive is complete, a stored item it did not see is checked as removed.
DRIVE_RELISTED = "relisted_without_token"
DRIVE_RESTRICTION_FLAGS = ("driveMembersOnly", "domainUsersOnly")
# Set once a full read has written the audience grants (discoverable domain and "anyone" shares).
DISCOVERABLE_SHARES_SYNC_POINT_KEY = "discoverable_shares_read"
# Groups holding the enabled people a discoverable share is open to: everyone ("anyone" shares), and one per
# verified domain (domain shares). Ids have no "@", so they are never mistaken for a Workspace group.
ALL_MEMBERS_GROUP_ID = "workspace-members"
DOMAIN_MEMBERS_GROUP_PREFIX = "domain-members:"
# Google's answers, per verified domain D and each other verified domain E, to whether a share with D reaches the
# people of E, and how long one is trusted before it is asked again.
DOMAIN_REACH_SYNC_POINT_PREFIX = "domain_share_reach_"
DOMAIN_REACH_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000
# A check that learns nothing keeps the last answer; a yes not answered again for this long reaches D's own people only.
DOMAIN_REACH_KEEP_MAX_MS = 30 * 24 * 60 * 60 * 1000
# Files kept per domain to ask that with, and at most this many with the same owners.
REACH_CANDIDATES = 6
REACH_CANDIDATES_PER_OWNER = 2
# The membership digests of the audience groups as last written, so an unchanged group is not written again.
AUDIENCE_DIGESTS_SYNC_POINT_KEY = "audience_group_digests"
# All of them are written again once the last full write is this old: an edge removed in the store, not at the source
# (a person removed and added back), comes back.
AUDIENCE_REWRITE_MAX_AGE_MS = 24 * 60 * 60 * 1000
# People of an audience asked whether they can still open a file. Everyone in an audience has the same access, so
# a clean "no" from each of them shows the share is gone; more than one allows for a person who cannot use Drive.
AUDIENCE_PROBES = 3
# Set when a drive's items were synced under assumed restrictions: the next answer that has them lists it in full.
DRIVE_RESTRICTIONS_ASSUMED = "assumed"
# On a user's checkpoint: read the files shared with them again before the token moves on (a drive's limits changed).
RESEED_SHARED_WITH_ME = "reseed_shared_with_me"
# On a checkpoint: items its listing failed to read, read again by id on later runs until each one succeeds, so a
# checkpoint that moves on past a failure gives nothing up. Past the cap the listing itself is read again instead.
FAILED_ITEMS = "failed_items"
MAX_FAILED_ITEMS = 500
# On a user's checkpoint: items of their change feed that still failed when the feed stopped holding for them (after
# MAX_HELD_RUNS), read again by id on later runs like FAILED_ITEMS. Kept apart from FAILED_ITEMS, which belongs to
# the shared-with-me re-read.
FEED_FAILED_ITEMS = "feed_failed_items"
# Per user, on keys of their own: the items past MAX_FAILED_ITEMS still to read again by id, in turn, MAX_FAILED_ITEMS a
# run ahead of that run's new ones, so the change feed never starts over for them. The first key holds the first part
# and the count of parts ("parts"); the others are "<key>_part<n>".
FEED_FAILED_QUEUE_SYNC_POINT_PREFIX = "feed_failed_queue_"
# On the connector's checkpoint: stored My Drive items whose permission list came back empty, with the runs in a
# row it did, as JSON text of {file id: runs}. After MAX_HELD_RUNS their grants are cut down to what is proven.
EMPTY_LIST_RUNS_SYNC_POINT_KEY = "empty_permission_list_runs"
# Removed files whose check stayed undecided for MAX_UNRECOGNISED_403_RUNS runs, as "fileId:driveId", per user and per
# user and shared drive, on keys of their own: re-reading a feed in full deletes its checkpoint, never these. Each is
# kept and checked again on later runs until a clean answer settles it, without holding anything. None is ever dropped
# unsettled: a list holds MAX_UNDECIDED_REMOVALS entries per key and goes on to "<key>_part<n>" keys, n from 1, their
# count kept as UNDECIDED_PARTS on the first key. A run checks one part again, the parts in turn (UNDECIDED_NEXT_PART).
UNDECIDED_REMOVALS_SYNC_POINT_PREFIX = "undecided_removals_"
# Per user: items below a folder they lost whose check of their own access failed, asked again on later runs. Not an
# undecided removal: nothing reported these items removed, so they are never settled as one.
# Items whose sharing nobody synced can read again and whose holders' check failed, asked again on later runs.
HOLDER_RECHECK_SYNC_POINT_KEY = "drive_holder_recheck"
UNDECIDED_REMOVALS = "entries"
MAX_UNDECIDED_REMOVALS = MAX_FAILED_ITEMS
UNDECIDED_PARTS = "parts"
UNDECIDED_NEXT_PART = "next_part"
# Every undecided list's first key, so a full sync's cleanup spares their files whoever is synced (`keys`).
UNDECIDED_REMOVAL_KEYS_SYNC_POINT_KEY = "undecided_removal_keys"
# On the connector's checkpoint: the shared drives every member has listed again once, so no grant an earlier
# version gave a reader of an item to stand in for their membership is left on the items they can see.
STAND_IN_CLEANUP_SYNC_POINT_KEY = "stand_in_grants_cleared"
STAND_IN_CLEANED_DRIVES = "drives"
# On the connector's checkpoint: folders that turned limited whose stored descendants still need checking for
# members the limit cuts out, as JSON text of [{"drive", "folder", "after": last record id checked}] (a graph store
# may not hold a list of objects as a property).
LIMITED_SUBTREES_SYNC_POINT_KEY = "limited_subtrees_pending"
# Descendants checked per run; the rest wait for the next run.
LIMITED_SUBTREE_MAX_CHECKS = 2000
# The list of the unseen audience files a full sync's cleanup could not decide, tied to no user (no source user id is
# "kept"): every run checks them again, as those of a user no longer in the directory.
UNDECIDED_KEPT_KEY = f"{UNDECIDED_REMOVALS_SYNC_POINT_PREFIX}kept"
# Records noted kept through a full sync per call.
KEPT_RECORDS_BATCH = 100
# The ids of the items that failed in the listing this task is reading (each user's sync runs in its own task).
_failed_items: ContextVar[set[str] | None] = ContextVar("drive_failed_items", default=None)
# The grants the reindex this task runs has written (None outside a reindex): its outside collaborators need app
# membership from it, as a sync gives them theirs.
_reindex_grants: ContextVar[list[Permission] | None] = ContextVar("drive_reindex_grants", default=None)


def _note_grants(permissions: Iterable[Permission]) -> None:
    if (granted := _reindex_grants.get()) is not None:
        granted.extend(permissions)
class _Withdrawal(Enum):
    """What applying a deletion or removal did, recorded for the user's sync only from that outcome (never before
    it): `_record_withdrawal`."""

    DELETED = "deleted"  # gone for everyone: deleted from the store, or in the trash
    LOST = "lost"  # this user's grant went; the item stays for whoever still opens it
    KEPT = "kept"  # still open to someone; nothing changes for a new record of it
    # Removed with nothing stored: deleted, moved, or lost by this user alone, not known which. A new record of it
    # waiting in the batch is settled when flushed: written for the others if one of them can still open it.
    NOT_STORED = "not_stored"


@dataclass
class _SyncWithdrawals:
    """Per user sync (its own task): what it withdrew since a new record of each item last joined its batch. New
    records are written when the batch is flushed, while a deletion or removal applies to the store at once and finds
    nothing stored yet, so the flush settles them by the recorded outcome (`_Withdrawal`)."""

    user_email: str
    deleted: set[str] = field(default_factory=set)
    lost: set[str] = field(default_factory=set)
    # Removed with nothing stored (`_Withdrawal.NOT_STORED`): a new record of it is checked when flushed.
    unsettled: set[str] = field(default_factory=set)
    # Kept below a folder that went (still open elsewhere): what is below them is not taken along.
    kept: set[str] = field(default_factory=set)
    # A folder, or an item of unknown kind, was deleted: a record whose folders above are unknown may be below it.
    folder_deleted: bool = False


_withdrawals: ContextVar[_SyncWithdrawals | None] = ContextVar("drive_sync_withdrawals", default=None)


def _record_withdrawal(file_id: str | None, outcome: "_Withdrawal | None", *, folder: bool = False) -> None:
    """Record what a deletion or removal of the item did, for the flush of this user's sync."""
    w = _withdrawals.get()
    if w is None or not file_id or outcome is None:
        return
    if outcome is _Withdrawal.DELETED:
        w.deleted.add(file_id)
        w.folder_deleted = w.folder_deleted or folder
    elif outcome is _Withdrawal.LOST:
        w.lost.add(file_id)
    elif outcome is _Withdrawal.NOT_STORED:
        w.unsettled.add(file_id)
    elif outcome is _Withdrawal.KEPT:
        w.kept.add(file_id)
FILTER_CLEANUP_PAGE_SIZE = 500



def _failure_summary(error: Exception) -> str:
    """What a failed source call said, safe to log: the HTTP status and Drive's reasons, never the request."""
    if isinstance(error, HttpError):
        reasons = ", ".join(sorted(drive_error_reasons(error))) or "no reason given"
        return f"HTTP {error.resp.status}: {reasons}"
    return type(error).__name__


def _is_audience_group(group_id: str | None) -> bool:
    return bool(group_id) and (group_id == ALL_MEMBERS_GROUP_ID or group_id.startswith(DOMAIN_MEMBERS_GROUP_PREFIX))


def _email_domain(email: str | None) -> str:
    return (email or "").lower().rpartition("@")[2]


def _sole_domain_share(permissions: list[dict]) -> tuple[str, list[str]] | None:
    """(domain, owner emails) when a file's only permissions are its owners and one discoverable domain share: then
    a person of another domain can open it only if that share reaches them. None otherwise."""
    live = [p for p in permissions if not p.get("deleted")]
    owners = [p for p in live if p.get("role") == "owner"]
    shares = [p for p in live if p.get("role") != "owner"]
    if not owners or any(p.get("type") != "user" or not p.get("emailAddress") for p in owners) or len(shares) != 1:
        return None
    share = shares[0]
    if share.get("type") != "domain" or share.get("allowFileDiscovery") is not True or not share.get("domain"):
        return None
    return share["domain"].lower(), [p["emailAddress"].lower() for p in owners]


def _add_reach_candidate(candidates: list[dict], candidate: dict) -> None:
    if (
        len(candidates) < REACH_CANDIDATES
        and all(c["file_id"] != candidate["file_id"] for c in candidates)
        and sum(c["owners"] == candidate["owners"] for c in candidates) < REACH_CANDIDATES_PER_OWNER
    ):
        candidates.append(candidate)


def _role_rank(permission: Permission | None, stored_role: str | None = None) -> int:
    """How much a grant (or, without one, a stored role) allows, to keep a person's highest."""
    return PERMISSION_HIERARCHY.get(permission.type.value if permission else stored_role or "", 0)


def _delegated_scopes() -> list[str]:
    """Every scope this connector's delegated tokens ask for: Drive as each user, the directory as the admin.
    A domain-wide delegation grant missing any of them makes Google refuse the whole token request."""
    return merge_scopes(GoogleClient.delegated_scopes_for("drive"), GoogleClient.delegated_scopes_for("admin"))


class _ItemReadFailed(Exception):
    """An item's permissions could not be read: it is neither changed nor unchanged."""


class _EmptyPermissionList(RuntimeError):
    """A permission list with no entries where the item must have some: not an answer for it."""


class _RemovalUndecided(RuntimeError):
    """Whether anyone but the user who lost a file can still open it is not known yet."""


class _Settled(Enum):
    """What checking an undecided removal again found. Only KEPT and REMOVED take the file off its list: a check
    that decided nothing leaves it there, to be checked again."""

    KEPT = "kept"
    # Kept because someone else still opens it, while the reporting user could not: off its list like KEPT, and
    # this user's grant went.
    LOST = "lost"
    REMOVED = "removed"
    UNDECIDED = "undecided"
    NOT_STORED = "not_stored"  # nothing was stored for it: off its list like REMOVED


@ConnectorBuilder("Drive Workspace")\
    .in_group("Google Workspace")\
    .with_description("Sync files and folders from Google Drive")\
    .with_categories(["Storage"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_resilience_config(
        # The vendor's quota is the org's shared budget (app.services.rate_budget.families), which this policy
        # takes from; the rate is this process's own cap when that budget is unreachable. Retries stay the
        # connector's own (max_retries 0), as before.
        rate_limit=100,
        max_retries=0,
    )\
    .with_auth([
        AuthBuilder.type(AuthType.CUSTOM).fields([
                AuthField(
                    name="adminEmail",
                    display_name="Admin Email",
                    placeholder="admin@yourdomain.com",
                    description="Google Workspace administrator email address used for domain-wide delegation.",
                    field_type="TEXT",
                    required=True,
                ),
                AuthField(
                    name="serviceAccountJson",
                    display_name="Service Account JSON",
                    placeholder="Click to upload service account JSON file",
                    description="Upload the service account JSON key file from Google Cloud Console. Go to IAM & Admin > Service Accounts > Keys to create one.",
                    field_type="FILE",
                    required=True,
                    min_length=0,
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
                    is_secret=True,
                ),
            ])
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
            name=SyncFilterKey.DRIVE_IDS,
            display_name="Shared Drives",
            filter_type=FilterType.MULTISELECT,
            category=FilterCategory.SYNC,
            description="Restrict sync to specific shared drives. Leave empty to sync all.",
            option_source_type=OptionSourceType.DYNAMIC,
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
            display_name="Index Items Shared by me",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of items shared by me",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name="shared_with_me",
            display_name="Index Items Shared With Me",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of shared with me items",
            default_value=True
        ))
        .with_webhook_config(False, [])
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .add_sync_custom_field(CommonFields.batch_size_field())
        .with_sync_support(True)
        .with_agent_support(True)
    )\
    .build_decorator()

class GoogleDriveTeamConnector(BaseConnector):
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
            GoogleDriveTeamApp(connector_id),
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
        self.user_sync_point = _create_sync_point(SyncDataPointType.USERS)
        self.user_group_sync_point = _create_sync_point(SyncDataPointType.GROUPS)
        self.connector_id = connector_id

        # Batch processing configuration
        self.batch_size = 100
        self._sync_ledger = FullSyncLedger()
        # Guards the read-modify-write of the undecided lists' key index across concurrent user tasks.
        self._undecided_keys_lock = asyncio.Lock()
        # The undecided lists this run checked again; the rest are checked after every user's run.
        self._undecided_visited: set[str] = set()
        # The files on an undecided list, as read before this run's stale-record cleanup.
        self._undecided_file_ids: set[str] = set()
        self._run_report: DriveRunReport | None = None
        # Keyed by impersonated user: a target one user can read says nothing about another.
        self._shortcut_cache: dict[str, dict[str, dict]] = {}
        self.max_concurrent_batches = 1 # set to 1 for now to avoid write write conflicts for small number of records

        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

        # Folder-scope filter state, rebuilt per sync run in run_sync().
        # A folder subtree is a property of the source, not of the viewer, so a folder is
        # expanded once by whichever user can list it and the union is shared run-wide.
        self._folder_seed_ids: set = set()
        self._expanded_folder_ids: set = set()
        self._blocked_folder_ids: set = set()
        # Selected folders no synced user could see once every user had tried, this run.
        self._unseen_folder_ids: set = set()
        self._tracked_folder_ids: set = set()
        # Folders some user could not probe for an unrecognised 403, and folders that
        # some user did probe cleanly, this run.
        self._folder_probe_403s: dict[str, HttpError] = {}
        self._folders_probed: set = set()
        self._folder_scope_lock = asyncio.Lock()

        # Shared drives that have a record group, from the org-wide domain-admin listing.
        # Decides where a shared-with-me item is filed, not whether it syncs: membership is
        # per-user and lives alongside the user being synced.
        self._synced_drive_ids: set = set()
        self._drive_has_member_cache: dict[str, bool] = {}
        self._drive_member_emails: dict[str, list[str]] = {}
        # Per shared drive, this run: the synced users who are its Managers.
        self._drive_managers: dict[str, tuple[list[str], list[str]]] = {}
        self._manager_sources: dict[str, GoogleDriveDataSource] = {}
        # (item id, None for a member of its drive, else the reader): the item's list read as a Manager, this run.
        self._manager_reads: dict[tuple[str, str | None], tuple | None] = {}
        self._manager_read_locks: dict[tuple[str, str | None], asyncio.Lock] = {}
        # This run: drives listed again once (STAND_IN_CLEANUP_SYNC_POINT_KEY), and per drive the folders that turned
        # limited (every limited folder of a drive listed again once).
        self._upgrade_drives: set[str] = set()
        self._limited_subtrees: dict[str, set[str]] = {}
        self._limited_pending_lock = asyncio.Lock()
        # This run: the empty-list runs per stored My Drive item (EMPTY_LIST_RUNS_SYNC_POINT_KEY), and the items counted.
        self._empty_list_runs: dict[str, int] | None = None
        self._empty_list_counted: set[str] = set()
        self._empty_list_lock = asyncio.Lock()
        self._empty_list_readers: dict[str, set[str]] = {}
        # Drives with a member group the directory will not list: who else can open their files is unknown.
        self._drive_members_unread: set[str] = set()
        # Per shared drive, this run: its member list (read once, as the admin), and the drives where a Manager,
        # Content manager or Contributor group could not be listed, so who can read sharing is unknown.
        self._drive_acls: dict[str, list[Permission]] = {}
        self._drive_sharers_unread: set[str] = set()
        # Per shared drive, this run: its restrictions, and the people and groups that are members.
        self._drive_restrictions: dict[str, dict[str, bool]] = {}
        self._assumed_restrictions: set[str] = set()
        self._drive_principals: dict[str, tuple[set[str], set[str]]] = {}
        # Per (user, folder), this run: the folder's sharing as that user reads it, None when unreadable.
        self._parent_grant_cache: dict[tuple[str, str], list[dict] | None] = {}
        # Each permission id's address, as any read this run gave it: Drive leaves some addresses out of some
        # members' lists, and the same id is the same person.
        self._grant_emails_this_run: dict[str, str] = {}
        # User syncs run concurrently and each rewrites the stored foreign-drive membership.
        self._foreign_drives_lock = asyncio.Lock()
        # Foreign drives already written this run: one write per run keeps a full sync from unlinking them.
        self._foreign_drives_written: set[str] = set()
        # Per run: (drive id, folder id) of each foreign drive's folder that turned limited this run, whose members'
        # own grants below it are checked with Google (`_check_foreign_limited_subtrees`).
        self._foreign_limited_folders: set[tuple[str, str]] = set()
        # The stored foreign-folder checks: their own lock, so an item never waits on a slow membership change.
        self._foreign_limited_lock = asyncio.Lock()
        # Per run: leavers whose grant removal failed, tried again next run rather than on each user's sync.
        self._leaver_cleanup_failed: set[tuple[str, str]] = set()
        # Per run: the admin's drives.get answer for each drive missing from its listing (True: it exists, so it is
        # this Workspace's; False: foreign; None: not known).
        self._foreign_drive_confirmed: dict[str, bool | None] = {}
        self._admin_drive_names: dict[str, str] = {}  # what the admin's drives.get named each drive, this run
        self._group_people: dict[str, set[str] | None] = {}
        self._warned_groups: set[tuple[str, str]] = set()
        self._hidden_groups: dict[str, set[str]] = {}
        self._group_digests: dict[str, dict[str, str]] = {}
        self._account_domains: set[str] | None = None
        self._refreshed_folders: set[str] = set()
        # My Drive records whose holders were asked this run whether they can still open them, and the sources asked.
        self._holders_checked: set[str] = set()
        self._holder_sources: dict[str, GoogleDriveDataSource] = {}
        # Shared drives whose unseen items were checked this run after a relist (`_check_unseen_after_relist`).
        self._relist_checked: set[str] = set()
        self._group_members_cache: dict[str, set[str] | None] = {}
        self._deployment_emails: set[str] | None = None
        # Every shared drive in the domain before the DRIVE_IDS filter, to tell a shared
        # drive's records from My Drive ones when that filter is checked.
        self._listed_shared_drive_ids: set = set()
        # And the other organizations' drives this deployment tracks, which that listing never has.
        self._foreign_drive_ids_filtered: set[str] = set()
        self._shared_drives_listed = False
        self._kept_drives_noted: set[str] = set()

        # Collaborators granted access to a file but outside this Workspace domain.
        # Accumulated across the run and flushed once at the end, so an email repeated
        # across thousands of files costs one membership write.
        self._external_emails: set[str] = set()

        # Google clients and data sources (initialized in init())
        self.admin_client: Optional[GoogleClient] = None
        self.drive_client: Optional[GoogleClient] = None
        self.admin_data_source: Optional[GoogleAdminDataSource] = None
        self.drive_data_source: Optional[GoogleDriveDataSource] = None
        self.config: Optional[Dict] = None
        logging.getLogger('googleapiclient.http').setLevel(logging.ERROR)

        # Acquired in init(), once the factory has injected the shared pool.
        # Every GoogleDriveDataSource / GoogleAdminDataSource this connector
        # constructs (service-account and per-user impersonated alike) shares the
        # one lease, so a large workspace sync stays within its cap.
        self._drive_executor: ThreadPoolLease | None = None

        self._user_status = UserStatusTracker(self.user_sync_point)
        # Accounts that cannot sign in (suspended, archived, deleted), and those active again this run.
        self._inactive_emails: set[str] = set()
        self._returning_emails: set[str] = set()
        # Whether this run's user listing was cut (an empty page before its end); see _sync_users.
        self._listing_cut = False
        # This sync's user listing: each user's primary email and aliases (but the admin's aliases: a creator using
        # one is the admin), so a creator the directory lists is never linked to the admin.
        self._user_listing: SourceUserListing | None = None

        # Store synced users for use in batch processing
        self.synced_users: List[AppUser] = []
        self.synced_user_emails: set[str] = set() # to filter out non workspace emails during shared drive file share processing
        # Audience groups written by the last user listing; a discoverable share grants only these.
        self._audience_groups: set[str] = set()
        self._audience_loaded = False
        # Who is in each audience group as last written, and the domains of each person's alias addresses.
        self._audience_members: dict[str, set[str]] = {}
        self._alias_domains: dict[str, set[str]] = {}
        # Files that can ask how far a domain's share reaches, by domain.
        self._reach_candidates: dict[str, list[dict]] = {}
        # When this run began: an answer or a look at a file from before it is from an earlier run.
        self._run_started_at = 0

    async def init(self) -> bool:
        """Initialize the Google Drive enterprise connector with service account credentials and services."""
        try:
            self._drive_executor = self._thread_lease(_DRIVE_TEAM_MAX_CONCURRENCY)

            # Load connector config
            config = await self.config_service.get_config(
                f"/services/connectors/{self.connector_id}/config"
            )
            if not config:
                self.logger.error("Google Drive enterprise config not found")
                return False


            self.config = {"credentials": config}

            # Extract service account credentials JSON from config
            # GoogleClient.build_from_services expects credentials in 'auth' field
            credentials_json = config.get("auth", {})
            if not credentials_json:
                self.logger.error(
                    "Service account credentials not found in config. Ensure credentials JSON is configured under 'auth' field."
                )
                raise ValueError(
                    "Service account credentials not found. Ensure credentials JSON is configured under 'auth' field."
                )

            # Extract admin email from credentials JSON
            admin_email = credentials_json.get("adminEmail")
            if not admin_email:
                self.logger.error(
                    "Admin email not found in credentials. Ensure adminEmail is set in credentials JSON."
                )
                raise ValueError(
                    "Admin email not found in credentials. Ensure adminEmail is set in credentials JSON."
                )

            # Initialize Google Admin Client using build_from_services
            try:
                self.admin_client = await GoogleClient.build_from_services(
                    service_name="admin",
                    logger=self.logger,
                    config_service=self.config_service,
                    is_individual=False,  # This is an enterprise connector
                    version="directory_v1",
                    connector_instance_id=self.connector_id
                )

                # Create Google Admin Data Source from the client
                self.admin_data_source = GoogleAdminDataSource(
                    self.admin_client.get_client(),
                    executor=self._drive_executor,
                )

                self.logger.info(
                    "✅ Google Admin client and data source initialized successfully"
                )
            except Exception as e:
                self.logger.error(
                    f"❌ Failed to initialize Google Admin client: {e}",
                    exc_info=True
                )
                self._raise_setup_problem(e, admin_email)
                raise ValueError(f"Failed to initialize Google Admin client: {e}") from e

            # Initialize Google Drive Client using build_from_services
            try:
                self.drive_client = await GoogleClient.build_from_services(
                    service_name="drive",
                    logger=self.logger,
                    config_service=self.config_service,
                    is_individual=False,  # This is an enterprise connector
                    version="v3",
                    connector_instance_id=self.connector_id
                )

                # Create Google Drive Data Source from the client
                self.drive_data_source = self._with_metadata(GoogleDriveDataSource(
                    self.drive_client.get_client(),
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
                self._raise_setup_problem(e, admin_email)
                raise ValueError(f"Failed to initialize Google Drive client: {e}") from e

            self.logger.info("✅ Google Drive enterprise connector initialized successfully")
            return True

        except Exception as ex:
            self.logger.error(f"❌ Error initializing Google Drive enterprise connector: {ex}", exc_info=True)
            raise

    def _raise_setup_problem(self, error: Exception, admin_email: str | None) -> None:
        """Raise what an admin must fix (such as a key that is not a key file) in words they can act on."""
        message = message_for_connection_failure(error, personal=False, admin_email=admin_email, scopes=_delegated_scopes(),
                                                     client_id=self._service_account_client_id())
        if message:
            raise ConnectorInitError(message) from error

    async def _register_authenticated_identity(self) -> None:
        """Record which source account this connector is authenticated as, so a creator whose
        PipesHub email differs still resolves that account's permissions for this connector.
        The service account acts as the configured admin, so that admin is the account."""
        # First: a read below that fails must not keep a link this sync's listing rules out.
        await self.drop_authenticator_link_if_listed(self._user_listing)
        admin_email = (((self.config or {}).get("credentials") or {}).get("auth") or {}).get("adminEmail")
        if not self.admin_data_source or not admin_email:
            return
        email, source_user_id = None, None
        try:
            admin = await self.admin_data_source.users_get(userKey=admin_email)
            email, source_user_id = admin.get("primaryEmail"), admin.get("id")
        except Exception as e:
            self.logger.debug("Could not read the Google Workspace admin %s: %s", admin_email, e)
            return
        await self.register_authenticated_source_user(email, source_user_id, listing=self._user_listing)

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
                is_individual=False,
                version="v2",
                connector_instance_id=self.connector_id,
                delegated_scopes=list(scopes),
            )
            return client.get_client()

        self._drive_metadata = await source_metadata().drive_metadata(build, self.logger)

    async def run_sync(self) -> None:
        """
        Main entry point for the Google Drive enterprise connector.
        Implements enterprise sync workflow: users → groups → record groups → process batches.

        A run that could not read part of Drive still does everything else it can, then fails, so it is
        recorded as failed and nothing it did not read is treated as deleted. Setup problems are reported to
        the connector's owners in words they can act on (DriveRunReport).
        """
        self._sync_ledger = FullSyncLedger()
        self._run_report = self._new_run_report()
        try:
            await self._run_sync_steps()
            await keep_failed_items_linked(
                self.data_entities_processor, self.connector_id, self._sync_ledger, self.logger
            )
        except Exception as e:
            self._run_report.note_failure(e)
            self._run_report.note_unreadable_folders(sorted(self._blocked_folder_ids | self._unseen_folder_ids))
            await self._run_report.finish(complete=False)
            raise
        self._run_report.note_unreadable_folders(sorted(self._blocked_folder_ids | self._unseen_folder_ids))
        complete = not self._sync_ledger.has_gaps
        await self._run_report.finish(complete=complete)
        if not complete:
            raise incomplete_run_error(self._sync_ledger)

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A run that left part of Drive unread must not have the links of what it did not see removed. Items it
        failed to read are kept as stored instead (keep_failed_items_linked)."""
        return FullSyncCoverage(complete=self._sync_ledger.unlink_safe)

    def _service_account_client_id(self) -> str | None:
        """The service account's client ID from the saved key, the one an admin authorizes for delegation."""
        auth = ((self.config or {}).get("credentials") or {}).get("auth") or {}
        try:
            key = json.loads(auth.get("serviceAccountJson") or "{}")
        except (TypeError, ValueError):
            key = None
        # A key that parses to a list, a string or null is the unreadable-key case, not a crash.
        return (key.get("client_id") if isinstance(key, dict) else None) or auth.get("client_id")

    def _new_run_report(self) -> DriveRunReport:
        auth = ((self.config or {}).get("credentials") or {}).get("auth") or {}
        return DriveRunReport(
            personal=False,
            notify=self.notify,
            title=self._notification_title,
            sync_point=self.drive_delta_sync_point,
            logger=self.logger,
            admin_email=auth.get("adminEmail"),
            client_id=self._service_account_client_id(),
            scopes=_delegated_scopes(),
        )

    async def _run_sync_steps(self) -> None:
        try:
            # Needs nothing below, so a run that fails early still removes a link it should not keep.
            await self.drop_authenticator_link_if_listed()

            self.logger.info("Starting Google Drive enterprise connector sync")
            self._shortcut_cache = {}
            await self._refresh_drive_metadata()

            # Load sync and indexing filters
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "drive", self.connector_id, self.logger
            )

            # Reset the folder scope on every run so filter edits, folder moves and new
            # subfolders at the source are re-resolved rather than served from last run.
            folder_ids_filter = self.sync_filters.get_value(SyncFilterKey.FOLDER_IDS)
            self._folder_seed_ids = set(folder_ids_filter or ())
            self._expanded_folder_ids = set()
            self._blocked_folder_ids = set()
            self._unseen_folder_ids = set()
            self._tracked_folder_ids = set(self._folder_seed_ids)
            self._folder_probe_403s = {}
            self._folders_probed = set()
            self._synced_drive_ids = set()
            self._kept_drives_noted = set()
            self._drive_has_member_cache = {}
            self._drive_member_emails = {}
            self._drive_managers = {}
            self._manager_sources = {}
            self._manager_reads = {}
            self._manager_read_locks = {}
            self._upgrade_drives = set()
            self._limited_subtrees = {}
            self._empty_list_runs = None
            self._empty_list_counted = set()
            self._empty_list_readers = {}
            self._drive_members_unread = set()
            self._drive_acls = {}
            self._drive_sharers_unread = set()
            self._drive_restrictions = {}
            self._assumed_restrictions = set()
            self._drive_principals = {}
            self._parent_grant_cache = {}
            self._grant_emails_this_run = {}
            self._group_people = {}
            self._warned_groups = set()
            self._hidden_groups = {}
            self._group_digests = {}
            self._account_domains = None
            self._audience_groups = set()
            self._audience_loaded = False
            self._audience_members = {}
            self._reach_candidates = {}
            self._run_started_at = get_epoch_timestamp_in_ms()
            self._refreshed_folders = set()
            self._holders_checked = set()
            self._holder_sources = {}
            self._relist_checked = set()
            self._group_members_cache = {}
            self._deployment_emails = None
            self._foreign_drives_written = set()
            self._foreign_limited_folders = set()
            self._leaver_cleanup_failed = set()
            self._foreign_drive_confirmed = {}
            self._admin_drive_names = {}
            self._external_emails = set()
            self._undecided_visited = set()
            self._undecided_file_ids = set()
            if self._folder_seed_ids:
                self.logger.info(
                    f"📁 Folder filter active with {len(self._folder_seed_ids)} seed folder(s)"
                )

            # Step 1: Sync users
            self.logger.info("Syncing users...")
            async with self.removing_listed_authenticator_link_on_failure():
                await self._sync_users()
            await self._register_authenticated_identity()

            # Step 2: Sync user groups and their members
            self.logger.info("Syncing user groups...")
            await self._sync_user_groups()

            # Step 3: Sync record groups (drives) for users
            self.logger.info("Syncing record groups...")
            all_drives = await self._sync_record_groups()
            self._synced_drive_ids = {
                drive_id for drive in all_drives if (drive_id := drive.get("id"))
            }
            await self._restore_returning_users()
            await self._list_drives_again_once()

            # Step 4: Settle the folder filter scope across all users before any of
            # them syncs files, so nobody filters against a half-resolved scope
            if self._folder_seed_ids:
                self.logger.info("Resolving folder filter scope...")
                await self._resolve_folder_scope_across_users(
                    await self._get_users_to_sync(self.synced_users)
                )

            # Step 5: Process user drives in batches (includes personal drive and shared drives)
            self.logger.info("Processing user drives in batches...")
            # Use users synced in Step 1
            await self._process_users_in_batches(self.synced_users)
            await self._clear_cut_out_grants_below_limited_folders()
            await self._recheck_unvisited_undecided_removals()
            try:
                await self._recheck_parked_holders()
            except Exception as e:
                self.logger.warning(f"The items to check again could not be read ({type(e).__name__}); next run")
            if self._reach_candidates and len(self._account_domains or ()) > 1:
                # Files read this run can ask Google how far a domain share reaches, now or when it is asked again
                # (so they are kept); the groups follow its answer.
                await self._write_audience_groups()
            if self._folder_seed_ids and self._unresolved_filter_folders():
                # Files under a selected folder nobody could list fail the folder
                # filter without being seen, so cleanup would read them as deleted.
                self._sync_ledger.note_incomplete(
                    "no active user has an account in this Google Workspace" if self._run_report is not None and self._run_report.nobody_to_sync
                    else "a selected folder could not be listed by any synced user"
                )
            await self._keep_records_no_listing_may_show()
            self._sync_ledger.see_kept_ancestors()
            await reconcile_unseen_records(
                self.data_entities_processor,
                self.connector_id,
                self._sync_ledger,
                self.logger,
                keep=self._unseen_records_an_audience_may_open,
            )

            # Step 6: Remove what changed sync filters now leave out
            await self._remove_records_outside_filters()

            # Step 7: Grant external collaborators app membership. Runs after the file
            # steps because it resolves principals rather than creating them, so every
            # permission edge from step 5 must already be committed.
            await self._flush_external_app_users()

            # Step 8: drop membership for collaborators whose shares were revoked at the
            # source, or whose only shared files step 6 removed. Runs after step 7 so an
            # edge created moments ago is judged against the permissions this run wrote.
            await self._reap_external_app_users()

            self.logger.info("Google Drive enterprise connector sync completed successfully")

        except Exception as e:
            self.logger.error(f"❌ Error in Google Drive enterprise connector run: {e}", exc_info=True)
            raise

    async def _sync_users(self) -> None:
        """Sync all users from Google Workspace Admin API."""
        # The directory lists suspended and archived users too.
        listing = self._user_listing = SourceUserListing(includes_inactive=True)
        try:
            if not self.admin_data_source:
                self.logger.error("Admin data source not initialized. Call init() first.")
                raise ValueError("Admin data source not initialized")

            self.logger.info("Fetching all users from Google Workspace Admin API...")
            all_users: List[AppUser] = []
            alias_domains: dict[str, set[str]] = {}
            admin_address = (
                (((self.config or {}).get("credentials") or {}).get("auth") or {}).get("adminEmail") or ""
            ).strip().lower()
            page_token: Optional[str] = None
            listing_complete = True
            ambiguous_end = False
            self._listing_cut = False
            pages_read = 0

            while True:
                try:
                    # Fetch users with pagination
                    result = await self.admin_data_source.users_list(
                        customer="my_customer",
                        projection="full",
                        orderBy="email",
                        pageToken=page_token,
                        maxResults=500  # Maximum allowed by Google Admin API
                    )

                    # Paging follows the token alone: an empty page is not the end of the listing.
                    users_data = result.get("users", [])
                    if not users_data:
                        if result.get("nextPageToken"):
                            # More follows an empty page: users may be missing.
                            listing_complete = False
                        elif pages_read:
                            # Google ends a listing with a page that has users, but a directory whose size is an exact
                            # multiple of the page size may end this way: judged below by its fingerprint.
                            ambiguous_end = True
                    pages_read += 1

                    # Transform Google user dictionaries to AppUser objects
                    for user in users_data:
                        try:
                            # Get email
                            email = user.get("primaryEmail") or user.get("email", "")
                            if not email:
                                self.logger.warning(f"Skipping user without email: {user.get('id')}")
                                listing.add_row(None, user.get("id"))
                                continue
                            listing.add_row(email, user.get("id"))

                            # Get full name
                            name_info = user.get("name", {})
                            full_name = name_info.get("fullName", "")
                            if not full_name:
                                given_name = name_info.get("givenName", "")
                                family_name = name_info.get("familyName", "")
                                full_name = f"{given_name} {family_name}".strip()
                            if not full_name:
                                full_name = email  # Fallback to email if no name available

                            # Get title from organizations
                            title = None
                            organizations = user.get("organizations", [])
                            if organizations and len(organizations) > 0:
                                title = organizations[0].get("title")

                            # Suspended and archived accounts cannot sign in to Google, so they read nothing.
                            is_active = not (user.get("suspended", False) or user.get("archived", False))

                            # Convert creation time to epoch milliseconds
                            source_created_at = None
                            creation_time = user.get("creationTime")
                            if creation_time:
                                try:
                                    source_created_at = parse_timestamp(creation_time)
                                except Exception as e:
                                    self.logger.warning(f"Failed to parse creation time for user {email}: {e}")

                            app_user = AppUser(
                                app_name=self.connector_name,
                                connector_id=self.connector_id,
                                source_user_id=user.get("id", ""),
                                email=email,
                                full_name=full_name,
                                is_active=is_active,
                                title=title,
                                source_created_at=source_created_at
                            )
                            all_users.append(app_user)
                            raw_aliases = [*(user.get("aliases") or []), *(user.get("nonEditableAliases") or [])]
                            row_addresses = {a.strip().lower() for a in raw_aliases if isinstance(a, str) and a.strip()}
                            alias_domains[email.lower()] = {_email_domain(a) for a in row_addresses}
                            if any(not (isinstance(a, str) and a.strip()) for a in raw_aliases):
                                # An alias it could not read may be the authenticator's address.
                                listing.row_failed("a user alias that is not an address")
                            # An alias of the source account itself means the creator is that account's owner.
                            if admin_address not in {email.strip().lower(), *row_addresses}:
                                for alias in row_addresses:
                                    listing.add_row(alias, user.get("id"))

                        except Exception as e:
                            self.logger.error(f"Error processing user {user.get('id', 'unknown')}: {e}", exc_info=True)
                            # The creator's own row may be the one lost, which would make them look unlisted.
                            listing.row_failed(str(e))
                            continue

                    # Check for next page
                    page_token = result.get("nextPageToken")
                    if not page_token:
                        break

                    self.logger.info(f"Fetched {len(users_data)} users (total so far: {len(all_users)})")

                except Exception as e:
                    self.logger.error(f"Error fetching users page: {e}", exc_info=True)
                    raise

            if ambiguous_end and listing_complete:
                # The same listing on the next run is the directory's own size; a transient cut differs. It is kept
                # after a match, so an exact page-size directory stays complete.
                fingerprint = self._user_status.fingerprint(all_users)
                if not await self._user_status.fingerprint_is_remembered(fingerprint):
                    listing_complete = False
                    await self._user_status.remember_fingerprint(fingerprint)
            else:
                await self._user_status.forget_fingerprint()
            self._listing_cut = not listing_complete
            if not listing_complete:
                listing.cut("the user listing may be cut (an empty page before its end)")
            elif partial := await partial_directory_reason(self.admin_data_source, admin_address, self.logger):
                listing.cut(partial)
            else:
                listing.finish()
            if self._listing_cut:
                self.logger.warning(
                    "The user listing may be cut (an empty page before its end); no account's status is changed on this run"
                )
                self._sync_ledger.note_incomplete()

            if not all_users:
                self.logger.warning("No users found in Google Workspace")
                self.synced_users = []
                self.synced_user_emails = set()
                if self._listing_cut:
                    await self._hold_back_on_cut_listing(all_users)
                return

            # Process all users through the data entities processor
            self.logger.info(f"Processing {len(all_users)} users...")
            # A cut run does not link a listed account that cannot sign in: it may not be linked now.
            await self.data_entities_processor.on_new_app_users(
                all_users if listing_complete else [u for u in all_users if is_active_account(u)]
            )

            # Store users for use in batch processing
            self.synced_users = all_users
            self.synced_user_emails = {user.email.lower() for user in all_users if user.email}
            self._alias_domains = alias_domains
            if listing_complete:
                await self._apply_user_status(all_users)
            else:
                await self._hold_back_on_cut_listing(all_users)
            # Also on a cut listing: a person it leaves out is only left out of the groups until a complete one.
            await self._write_audience_groups()

            self.logger.info(f"✅ Successfully synced {len(all_users)} users")

        except Exception as e:
            self.logger.error(f"❌ Error syncing users: {e}", exc_info=True)
            raise

    async def _hold_back_on_cut_listing(self, listed: list[AppUser]) -> None:
        """What a cut user listing may be used for: narrowing only. Accounts it shows as unable to sign in lose their
        access now; accounts it does not show are unknown, and keep their groups and grants; nobody is restored and
        nothing is saved."""
        suspended = sorted(u.email.lower() for u in listed if u.email and not is_active_account(u))
        removed = 0
        for email in suspended:
            removed += await self.data_entities_processor.remove_user_access_to_connector(self.connector_id, email)
        if suspended:
            self.logger.info(f"{len(suspended)} account(s) shown unable to sign in lose access; removed {removed} grant(s)")
        self._inactive_emails = await self._user_status.inactive_on_partial_listing(listed)
        self._returning_emails = set()

    async def _apply_user_status(self, listed: list[AppUser]) -> None:
        """Take access away from accounts that can no longer sign in, and note the ones that came back.

        Called with a complete user listing. A suspended, archived or deleted account keeps no grant the
        connector wrote for it: it is left out of groups and item grants from now on, and what it was granted
        before is removed here. An account active again has its own listings read in full this run, which
        writes its grants back (`_restore_returning_users`).
        """
        change = await self._user_status.compare(listed)
        self._inactive_emails = change.inactive
        self._returning_emails = change.restore
        for email in sorted(change.withdraw):
            removed = await self.data_entities_processor.remove_user_access_to_connector(self.connector_id, email)
            self.logger.info(f"{email} can no longer sign in to Google Workspace; removed {removed} grant(s)")

    async def _write_audience_groups(self) -> None:
        """The groups a discoverable share grants: every enabled person ("anyone" shares), and one group per domain
        (domain shares) holding the enabled people whose address is on that domain, and those of each other domain
        that Google has shown a share with it reaches (`_domain_reach`).

        Groups, not an organization grant, because an organization grant also reaches guests and accounts
        that cannot sign in. A domain whose people are all gone is written empty, so no one keeps its access, and
        a change in Google's answer changes who is in the groups, not the grants on each file. A group whose people
        are the same as when it was last written is not written again, until AUDIENCE_REWRITE_MAX_AGE_MS has passed
        since all of them were.
        """
        enabled = [u for u in self.synced_users if u.is_active and not self._is_inactive_email(u.email)]
        by_domain: dict[str, list[AppUser]] = {}
        for user in enabled:
            by_domain.setdefault(_email_domain(user.email), []).append(user)
        domains_read = True
        try:
            domains = await self._workspace_domains()
        except Exception as e:
            self.logger.warning(f"Workspace domains could not be read; the domain groups only narrow this run: {e}")
            domains, domains_read = set(), False
        try:
            reach = await self._domain_reach(domains, enabled)
        except Exception as e:
            self.logger.warning(f"Could not settle how far domain shares reach; each reaches its own domain only: {e}")
            reach = {}
        audiences = {ALL_MEMBERS_GROUP_ID: ("Workspace members", enabled)}
        audiences.update({
            DOMAIN_MEMBERS_GROUP_PREFIX + d: (
                f"Members of {d}", [u for e in sorted({d, *reach.get(d, ())}) for u in by_domain.get(e, [])]
            )
            for d in set(by_domain) | domains
        })
        # The domains whose people each group may hold (None: everyone).
        allowed: dict[str, set[str] | None] = {ALL_MEMBERS_GROUP_ID: None}
        allowed.update({DOMAIN_MEMBERS_GROUP_PREFIX + d: {d, *reach.get(d, ())} for d in set(by_domain) | domains})
        try:
            stored_groups = {}
            all_stored = await self.data_entities_processor.get_all_user_groups(self.connector_id, raise_on_error=True)
            for stored in all_stored:
                gone = stored.source_user_group_id or ""
                stored_groups[gone] = stored
                if gone.startswith(DOMAIN_MEMBERS_GROUP_PREFIX) and gone not in audiences:
                    audiences[gone] = (stored.name, [])
                    allowed[gone] = set()  # no longer a verified domain: nobody
            if not domains_read:
                # Unknown is not empty: who a domain's group reaches cannot be worked out without the domains, so
                # each keeps its stored people, less those who cannot sign in, until they are read.
                allowed.update({g: None for g in audiences if g.startswith(DOMAIN_MEMBERS_GROUP_PREFIX)})
                self._sync_ledger.note_incomplete()
            if self._listing_cut or not domains_read:
                await self._write_audience_groups_on_cut_listing(audiences, allowed, stored_groups)
                self._audience_groups = set(audiences)
                self._audience_loaded = True
                return
            digests: dict[str, str] = {}
            for group_id, (_, members) in audiences.items():
                people = {f"{(u.email or '').lower()}|{u.source_user_id}" for u in members}
                digests[group_id] = f"{group_id}|{self._people_digest(people)}"
            try:
                saved = await self.drive_delta_sync_point.read_sync_point(AUDIENCE_DIGESTS_SYNC_POINT_KEY) or {}
            except Exception as e:
                self.logger.warning(f"Could not read which discoverable-share groups are up to date; writing them all: {e}")
                saved = {}
            now = get_epoch_timestamp_in_ms()
            full = now - int(saved.get("written_at") or 0) >= AUDIENCE_REWRITE_MAX_AGE_MS
            written = set() if full else set(saved.get("digests") or [])
            changed = sorted(g for g, digest in digests.items() if digest not in written or g not in stored_groups)
            # Not written, so a full sync in progress must be told they are kept, or the unlink after it removes
            # their members and every grant made to them.
            unchanged = set(digests) - set(changed)
            self.data_entities_processor.note_kept_user_groups(
                self.connector_id, [g for g in all_stored if g.source_user_group_id in unchanged]
            )
            if changed:
                # Forgotten first: a write that fails part way may have stored some of them, and none may then be
                # skipped as unchanged while the store holds other people than they should.
                await self.drive_delta_sync_point.update_sync_point(AUDIENCE_DIGESTS_SYNC_POINT_KEY, {
                    "digests": sorted(written - {e for e in written if e.rpartition("|")[0] in changed}),
                })
                await self.data_entities_processor.on_new_user_groups([
                    (
                        AppUserGroup(
                            source_user_group_id=group_id,
                            app_name=self.connector_name,
                            connector_id=self.connector_id,
                            name=audiences[group_id][0],
                            description="Enabled people a discoverable share is open to",
                        ),
                        audiences[group_id][1],
                    )
                    for group_id in changed
                ])
                await self.drive_delta_sync_point.update_sync_point(AUDIENCE_DIGESTS_SYNC_POINT_KEY, {
                    "digests": sorted(digests.values()),
                    "written_at": now if full else int(saved.get("written_at") or 0),
                })
        except Exception as e:
            # Like a group that failed in the listing: the stored groups stay as they were, grants are still
            # written to them, and the run is reported incomplete so the write is tried again.
            self._sync_ledger.note_incomplete()
            self.logger.error(f"Error writing the discoverable-share groups; the stored ones are kept: {e}", exc_info=True)
            return
        self._audience_groups = set(audiences)
        self._audience_members = {g: {(u.email or "").lower() for u in members} for g, (_, members) in audiences.items()}
        self._audience_loaded = True

    async def _write_audience_groups_on_cut_listing(
        self, audiences: dict[str, tuple[str, list[AppUser]]], allowed: dict[str, set[str] | None], stored_groups: dict
    ) -> None:
        """A cut user listing, or one read without the verified domains, may only narrow: a person it leaves out (or
        a domain group's person whose reach cannot be worked out) is unknown and keeps their place. Each group
        keeps its stored people, less those the listing shows unable to sign in and those on a domain the group may no
        longer hold (a narrower answer from Google applies at once), plus the listed people it should hold. Each group is
        then written in full again on the next complete listing."""
        # Forgotten first, so that write is not skipped as unchanged.
        await self.drive_delta_sync_point.update_sync_point(AUDIENCE_DIGESTS_SYNC_POINT_KEY, {"digests": [], "written_at": 0})
        self._audience_members = {}
        for group_id, (name, listed) in audiences.items():
            domains = allowed.get(group_id)
            held: set[str] = set()
            if group_id in stored_groups:
                for user in await self.data_entities_processor.get_users_with_permission_to_node(
                    stored_groups[group_id].id, CollectionNames.GROUPS.value, raise_on_error=True
                ):
                    email = (user.email or "").lower()
                    if not email:
                        continue
                    if self._is_inactive_email(email) or (domains is not None and _email_domain(email) not in domains):
                        await self.data_entities_processor.on_user_group_member_removed(group_id, email, self.connector_id)
                    else:
                        held.add(email)
            await self.data_entities_processor.on_new_user_groups([(
                AppUserGroup(
                    source_user_group_id=group_id,
                    app_name=self.connector_name,
                    connector_id=self.connector_id,
                    name=name,
                    description="Enabled people a discoverable share is open to",
                ),
                listed,
            )], replace_members=False)
            self._audience_members[group_id] = held | {(u.email or "").lower() for u in listed}

    async def _domain_reach(self, domains: set[str], enabled: list[AppUser]) -> dict[str, set[str]]:
        """For each verified domain D, the other verified domains whose people Google has shown a share with D reaches.

        Google documents only that a domain permission refers to its domain, not whether it reaches the account's
        other domains, so each pair of domains is asked on its own (`_reach_pair`): one answer says nothing of
        another. A yes counts only once a later run, asking other people, says yes too; a no counts at once. An answer
        is kept with the domains it was asked for, until it is DOMAIN_REACH_MAX_AGE_MS old or the domains change; a
        pair without one is asked again on the next run that has a file to ask with. Until then the share reaches D's
        own people only. A check that learns nothing (an error, or no file or person to ask) leaves the stored answer
        as it is and asks again next run, but a yes not answered again within DOMAIN_REACH_KEEP_MAX_MS is dropped.
        """
        if len(domains) < 2:
            return {}
        now = get_epoch_timestamp_in_ms()
        # Stamped with the run's start, so "from an earlier run" is exact: two runs never start in the same millisecond,
        # but one may start in the millisecond the last one wrote its answers.
        stamp = self._run_started_at or now
        reach: dict[str, set[str]] = {}
        for domain in sorted(domains):
            key = f"{DOMAIN_REACH_SYNC_POINT_PREFIX}{domain}"
            stored = await self.drive_delta_sync_point.read_sync_point(key) or {}
            # JSON text: the graph stores refuse nested maps.
            state = json.loads(stored.get("state") or "{}") if stored.get("domains") == sorted(domains) else {}
            answers: dict[str, list] = state.get("answers") or {}
            found = self._reach_candidates.get(domain) or []
            candidates: list[dict] = list(state.get("candidates") or [])
            for candidate in found:
                _add_reach_candidate(candidates, candidate)
            ordered: list[dict] | None = None
            for other in sorted(domains - {domain}):
                # [answer, when asked, the people who last said yes, when they did]
                covered, checked_at, yes_by, yes_at = answers.get(other) or [None, 0, [], 0]
                if now - int(checked_at) >= DOMAIN_REACH_MAX_AGE_MS or (
                    covered is None and (int(checked_at) < self._run_started_at or found)
                ):
                    if ordered is None:
                        ordered, candidates = await self._reach_candidates_in_order(domain, candidates, enabled)
                    result, people = await self._reach_pair(domain, other, ordered, enabled, set(yes_by))
                    if result:
                        # Someone who can briefly share each file with the person asked could make one run say yes.
                        confirmed = bool(yes_at) and int(yes_at) < self._run_started_at and not people & set(yes_by)
                        covered = True if confirmed else None
                        answers[other] = [covered, stamp, sorted(people), stamp]
                    elif result is False:
                        covered = False
                        answers[other] = [False, stamp, [], 0]
                    elif covered is None:
                        answers[other] = [None, stamp, yes_by, yes_at]
                    elif covered and now - int(checked_at) >= DOMAIN_REACH_KEEP_MAX_MS:
                        covered = None
                        answers[other] = [None, stamp, [], 0]
                        self.logger.warning(
                            f"Could not check again for {DOMAIN_REACH_KEEP_MAX_MS // 86_400_000} days whether a share "
                            f"with {domain} reaches the people of {other}; it reaches {domain} only until it is"
                        )
                    # Otherwise nothing was learned: the stored answer stands and is asked again next run.
                    if result is not None:
                        self.logger.info(
                            f"A share with {domain} {'does not reach' if result is False else 'reaches'} the people of "
                            f"{other}{'' if result is False or covered else '; asked again next run, of other people'}"
                        )
                if covered:
                    reach.setdefault(domain, set()).add(other)
            if ordered is not None or candidates != list(state.get("candidates") or []):
                await self.drive_delta_sync_point.update_sync_point(key, {
                    "domains": sorted(domains), "state": json.dumps({"answers": answers, "candidates": candidates}),
                })
        return reach

    async def _owner_view(self, source: GoogleDriveDataSource, file_id: str) -> tuple[str, tuple | None, list[str]] | None:
        """A My Drive file as its owner reads it now: a digest of everything the check depends on (its folder and
        every permission), its sole domain share as (domain, owners), and its folders. None in a shared drive or with
        more permissions than one page holds."""
        meta = await source.files_get(fileId=file_id, fields="id, driveId, parents, trashed", supportsAllDrives=True)
        listed = await source.permissions_list(
            fileId=file_id, supportsAllDrives=True, pageSize=100,
            fields="nextPageToken, permissions(id, type, role, domain, emailAddress, deleted, allowFileDiscovery)",
        )
        if meta.get("driveId") or meta.get("trashed") or listed.get("nextPageToken"):
            return None
        permissions = listed.get("permissions") or []
        sole = _sole_domain_share(permissions)
        parents = sorted(meta.get("parents") or [])
        state = json.dumps([parents, sorted(json.dumps(p, sort_keys=True) for p in permissions)])
        return hashlib.sha256(state.encode()).hexdigest()[:16], (sole[0], sorted(sole[1])) if sole else None, parents

    async def _reach_candidates_in_order(
        self, domain: str, candidates: list[dict], enabled: list[AppUser]
    ) -> tuple[list[dict], list[dict]]:
        """The candidates to ask with: still shared with the domain alone, outside a shared drive, and looking as
        they did on an earlier run, those at the top of the owner's My Drive first. And the candidates to keep, with
        how each looks now; only those found no longer fit to ask with (deleted, in the trash, shared otherwise) are
        left out, and one that could not be read for another reason is kept."""
        ranked: list[tuple[bool, dict]] = []
        keep: list[dict] = []
        for candidate in candidates:
            owner = next((u for u in enabled if (u.email or "").lower() in candidate["owners"]), None)
            if owner is None:
                continue
            try:
                source = await self._build_user_drive_data_source(owner)
                view = await self._owner_view(source, candidate["file_id"])
                if view is None or view[1] != (domain, candidate["owners"]):
                    continue
                root = (await source.files_get(fileId="root", fields="id")).get("id")
            except Exception as e:
                if isinstance(e, HttpError) and e.resp.status == HttpStatusCode.NOT_FOUND.value:
                    continue  # deleted, or no longer the owner's: it makes room for another file
                self.logger.warning(f"Could not read file {candidate['file_id']} to check how far a share with {domain} reaches: {e}")
                keep.append(candidate)
                continue
            if candidate.get("view") != view[0]:
                # New, or changed since: asked with only once a later run finds it the same.
                keep.append({**candidate, "view": view[0], "seen_at": self._run_started_at or get_epoch_timestamp_in_ms()})
                continue
            keep.append(candidate)
            if int(candidate.get("seen_at") or 0) < self._run_started_at:
                ranked.append((root not in view[2], candidate))
        return [c for _, c in sorted(ranked, key=lambda r: r[0])], keep

    async def _reach_pair(
        self, domain: str, other: str, ordered: list[dict], enabled: list[AppUser], exclude: set[str]
    ) -> tuple[bool | None, set[str]]:
        """Whether a share with `domain` reaches the people of `other`, asking no one in `exclude`: no as soon as a
        file says so, yes only once files of two different owners say so, as one owner can open a single file to the
        person being asked. None (unknown) otherwise. With the people who said yes."""
        covered_by: list[set[str]] = []
        people: set[str] = set()
        for candidate in ordered:
            answer, person = await self._probe_domain_reach(candidate, domain, other, enabled, exclude)
            if answer is False:
                return False, set()
            if answer and all(owners.isdisjoint(candidate["owners"]) for owners in covered_by):
                covered_by.append(set(candidate["owners"]))
                people.add(person)
                if len(covered_by) == 2:
                    return True, people
        return None, set()

    async def _probe_domain_reach(
        self, candidate: dict, domain: str, other: str, enabled: list[AppUser], exclude: set[str]
    ) -> tuple[bool | None, str]:
        """Open a My Drive file whose only permissions are its owners and one discoverable share with `domain`, as an
        enabled person of `other` with no address on `domain` and not in `exclude`, picked at random each time: found
        means the share reaches them, "not found" that it does not. The owner reads the file before and after, and it
        must look as it did on the earlier run and the same both times, or a share or move made in between could
        answer. None (unknown) for anything else: no such file or person any more, a change, or another error. With
        the person asked."""
        file_id, owners = candidate["file_id"], candidate["owners"]
        owner = next((u for u in enabled if (u.email or "").lower() in owners), None)
        people = [
            u for u in enabled
            if _email_domain(u.email) == other and (u.email or "").lower() not in owners
            and (u.email or "").lower() not in exclude
            and domain not in self._alias_domains.get((u.email or "").lower(), set())
        ]
        if owner is None or not people:
            return None, ""
        person = secrets.choice(people)
        email = (person.email or "").lower()
        try:
            owner_source = await self._build_user_drive_data_source(owner)
            before = await self._owner_view(owner_source, file_id)
            if before is None or before[1] != (domain, owners) or before[0] != candidate.get("view"):
                return None, email
            source = await self._build_user_drive_data_source(person)
            try:
                await source.files_get(fileId=file_id, fields="id", supportsAllDrives=True)
                answer = True
            except HttpError as e:
                if e.resp.status != HttpStatusCode.NOT_FOUND.value:
                    raise
                answer = False
            if await self._owner_view(owner_source, file_id) != before:
                self.logger.info(f"File {file_id} changed while checking how far a share with {domain} reaches; asked again later")
                return None, email
        except Exception as e:
            self.logger.warning(f"Could not check how far a share with {domain} reaches with file {file_id}: {e}")
            return None, email
        return answer, email

    async def _load_audience_groups(self) -> None:
        """The audience groups the store holds, when this process has not written them (a reindex or a failed
        write). Permissions are never written without knowing them: that would drop a stored audience grant."""
        if self._audience_loaded:
            return
        stored = await self.data_entities_processor.get_all_user_groups(self.connector_id, raise_on_error=True)
        self._audience_groups = {
            g.source_user_group_id for g in stored if _is_audience_group(g.source_user_group_id)
        }
        self._audience_loaded = True

    def _discoverable_audience(self, share: dict) -> str | None:
        """The group a discoverable domain or "anyone" share grants, or None. A link-only share is found by
        nobody without the URL, and a domain that is not one of the account's verified domains is another
        organization's. A domain share grants its domain's group, whose members `_write_audience_groups` sets.
        The caller reads the verified domains first, and fails the item when the group is not stored."""
        if share.get("allowFileDiscovery") is not True:
            return None
        kind = (share.get("type") or "").lower()
        if kind == "anyone":
            return ALL_MEMBERS_GROUP_ID
        if kind == "domain" and (domain := (share.get("domain") or "").lower()) in (self._account_domains or ()):
            return DOMAIN_MEMBERS_GROUP_PREFIX + domain
        return None

    async def _restore_returning_users(self) -> None:
        """An account active again lost its grants while it was not; reading its listings from the start
        writes them back. The first run after discoverable shares began to be stored reads everyone's, since
        an item already stored has no grant for them until it is read again, and so does the first run after the
        verified domains change: a share with a domain that was not one of them was stored without its grant, and a
        change feed reports no change on it."""
        marker = await self.drive_delta_sync_point.read_sync_point(DISCOVERABLE_SHARES_SYNC_POINT_KEY)
        domains = sorted(self._account_domains) if self._account_domains is not None else None
        read_all = not marker or (domains is not None and marker.get("domains") != domains)
        for user in self.synced_users:
            if not read_all and (user.email or "").lower() not in self._returning_emails:
                continue
            keys = [generate_record_sync_point_key(RecordType.DRIVE.value, "users", user.source_user_id)]
            keys += [
                generate_record_sync_point_key(RecordType.DRIVE.value, "drives", f"{user.source_user_id}_{drive_id}")
                for drive_id in sorted(self._listed_shared_drive_ids)
            ]
            for key in keys:
                await self.drive_delta_sync_point.delete_sync_point(key)
            self.logger.info(f"{user.email}: their Drive is read in full this run")
        if read_all:
            # Without a checkpoint a user's read starts over until it completes, so marking it now is enough.
            await self.drive_delta_sync_point.update_sync_point(
                DISCOVERABLE_SHARES_SYNC_POINT_KEY, {"done": True, **({"domains": domains} if domains is not None else {})}
            )
        await self._user_status.save()

    def _is_inactive_email(self, email: str | None) -> bool:
        # A connector built without init has no set. Nobody is known to be inactive until a user listing fills it.
        inactive = getattr(self, "_inactive_emails", ())
        return bool(email) and email.lower() in inactive

    def _external_collaborator(self, entity_type: EntityType, email: Optional[str]) -> Optional[str]:
        """The normalized email of a user grant outside this Workspace domain, else None.

        Guarded on a non-empty membership set: an empty one means user sync produced
        nothing, and treating the whole domain as external would flag every member.
        """
        if entity_type != EntityType.USER or not email or not self.synced_user_emails:
            return None
        normalized = email.lower()
        return None if normalized in self.synced_user_emails else normalized

    def _track_external_collaborator(self, entity_type: EntityType, email: Optional[str]) -> None:
        """Note a user grant whose email is outside this Workspace domain."""
        if external := self._external_collaborator(entity_type, email):
            self._external_emails.add(external)

    async def _flush_external_app_users(self, emails: Optional[Iterable[str]] = None) -> None:
        """Hand external collaborators (by default, those this sync accumulated) to the processor for app membership.

        Non-fatal: a sync that indexed every record should not be reported as failed
        because a visibility edge could not be written. The next run re-derives the set
        from source permissions and retries.
        """
        emails = list(self._external_emails if emails is None else emails)
        if not emails:
            return
        if self._listing_cut:
            # A person missing from a cut listing looks external: those on a domain of the listed people, of the last
            # complete listing, or verified for the Workspace (an alias domain with no listed account) are held back
            # (their membership waits for a complete listing). If the verified domains cannot be read, the listed and
            # last complete listing's domains still hold people back, and this run's collaborators are not dropped.
            try:
                verified = await self._workspace_domains()
            except Exception as e:
                self.logger.warning(f"Workspace domains could not be read; holding back by the listed domains only: {e}")
                verified = set()
            domains = {e.rpartition("@")[2] for e in self.synced_user_emails} | await self._user_status.known_domains() | verified
            emails = [e for e in emails if e.rpartition("@")[2] not in domains]
            if not emails:
                return
        try:
            await self.data_entities_processor.on_external_app_users(
                emails, self.connector_id
            )
            self.logger.info(
                "✅ Granted app membership to %d external collaborator(s)", len(emails)
            )
        except Exception as e:
            self.logger.error(
                f"❌ Failed to grant app membership to external collaborators: {e}",
                exc_info=True,
            )

    async def _reap_external_app_users(self) -> None:
        """Drop external membership edges whose underlying share no longer exists.

        Non-fatal for the same reason as the flush: a sync that indexed every record
        should not be reported as failed because a cleanup pass did not finish. The next
        run re-derives the same set.
        """
        try:
            await self.data_entities_processor.reap_external_app_users(self.connector_id)
        except Exception as e:
            self.logger.error(
                f"❌ Failed to reap stale external app relations: {e}", exc_info=True
            )

    async def _sync_user_groups(self) -> None:
        """Sync user groups and their members from Google Workspace Admin API."""
        try:
            if not self.admin_data_source:
                self.logger.error("Admin data source not initialized. Call init() first.")
                raise ValueError("Admin data source not initialized")

            self.logger.info("Fetching all groups from Google Workspace Admin API...")
            page_token: Optional[str] = None
            total_groups_processed = 0
            listed_group_ids: set[str] = set()

            while True:
                try:
                    # Fetch groups with pagination
                    result = await self.admin_data_source.groups_list(
                        customer="my_customer",
                        orderBy="email",
                        pageToken=page_token,
                        maxResults=200  # Maximum allowed by Google Admin API
                    )

                    groups_data = result.get("groups", [])

                    # Process each group
                    for group in groups_data:
                        if group.get("email"):
                            listed_group_ids.add(group["email"].lower())
                        try:
                            await self._process_group(group)
                            total_groups_processed += 1
                        except Exception as e:
                            # The group keeps its stored members, and the run is not a complete read.
                            self._sync_ledger.note_incomplete()
                            self.logger.error(
                                f"Error processing group {group.get('id', 'unknown')}: {e}",
                                exc_info=True
                            )
                            continue

                    # Check for next page
                    page_token = result.get("nextPageToken")
                    if not page_token:
                        break

                    self.logger.info(f"Processed {len(groups_data)} groups (total so far: {total_groups_processed})")

                except Exception as e:
                    self.logger.error(f"Error fetching groups page: {e}", exc_info=True)
                    raise

            self.logger.info(f"✅ Successfully synced {total_groups_processed} user groups")
            await self._remove_deleted_groups(listed_group_ids)

        except Exception as e:
            self.logger.error(f"❌ Error syncing user groups: {e}", exc_info=True)
            raise

    async def _remove_deleted_groups(self, listed_group_ids: set[str]) -> None:
        """Delete the stored groups a complete listing no longer has, once the directory confirms each is gone.

        A deleted Workspace group keeps its members in PipesHub otherwise, and with them every grant made to
        the group. The directory documents no error answers for members.list
        (https://developers.google.com/workspace/admin/directory/reference/rest/v1/members/list), so its "not
        found" is confirmed with groups.get for that exact group. A group members.list answers for is written
        with the membership it lists now (none when the answer is empty), read the way a listed group's is; a
        group whose members cannot all be read, or whose answer is neither, is kept as stored for the next run.
        """
        stored = await self.data_entities_processor.get_all_user_groups(self.connector_id, raise_on_error=True)
        kept: list[AppUserGroup] = []
        for group in stored:
            group_id = (group.source_user_group_id or "").lower()
            if not group_id or "@" not in group_id or group_id in listed_group_ids:
                continue
            state = await self._unlisted_group_state(group_id)
            if state in ("empty", "members"):
                if not await self._write_unlisted_group(group, state):
                    kept.append(group)
                continue
            if state != "gone":
                kept.append(group)
                continue
            self.logger.info(f"Group {group_id} was deleted in Google Workspace; removing it and its access")
            await self.data_entities_processor.on_user_group_deleted(group.source_user_group_id, self.connector_id)
        # A kept group was not rewritten this run, so the full sync's unlink would otherwise drop its members.
        self.data_entities_processor.note_kept_user_groups(self.connector_id, kept)

    async def _unlisted_group_state(self, group_id: str) -> str:
        """What the directory says of a group missing from the listing: "gone" only when members.list and
        groups.get both answer 404, "empty" when members.list answers that it has no members, "members" when it
        lists members, else "kept"."""
        try:
            answer = await self.admin_data_source.members_list(groupKey=group_id, maxResults=1)
        except HttpError as e:
            if e.resp.status != HttpStatusCode.NOT_FOUND.value:
                self.logger.warning(f"Could not confirm that group {group_id} was deleted; keeping it: {e}")
                return "kept"
            try:
                await self.admin_data_source.groups_get(groupKey=group_id)
            except HttpError as again:
                if again.resp.status != HttpStatusCode.NOT_FOUND.value:
                    self.logger.warning(f"Could not confirm that group {group_id} was deleted; keeping it: {again}")
                    return "kept"
                return "gone"
            self.logger.warning(f"Group {group_id} is missing from the listing but still exists; keeping it")
            return "kept"
        if self._is_empty_members_answer(answer):
            return "empty"
        if isinstance(answer, dict) and isinstance(answer.get("members"), list) and answer["members"]:
            return "members"
        self.logger.warning(f"Group {group_id} is missing from the listing but still exists; keeping it")
        return "kept"

    @staticmethod
    def _is_empty_members_answer(answer: object) -> bool:
        """Whether a members.list answer says the group has no members. The directory leaves an empty list's
        key out, so an answer without it counts only when its kind marks it a members list; any other shape
        is unknown, not empty."""
        if not isinstance(answer, dict) or answer.get("nextPageToken"):
            return False
        if "members" in answer:
            return answer["members"] == []
        return answer.get("kind") == "admin#directory#members"

    async def _write_unlisted_group(self, group: AppUserGroup, state: str) -> bool:
        """Write a stored group the listing left out with the membership the directory gives it now ("empty":
        none; "members": every page read, nested members included), so a user who left it loses the access
        granted to it. False when the members cannot all be read, or the write fails (the run is then
        incomplete); the group is then kept as stored."""
        group_id = group.source_user_group_id
        app_users: list[AppUser] = []
        if state == "members":
            try:
                app_users = await self._group_app_users(group_id, conclusive=True)
            except Exception as e:
                self.logger.warning(f"Could not read all members of group {group_id}; keeping it as stored: {e}")
                return False
        try:
            await self.data_entities_processor.on_new_user_groups([(group, app_users)])
        except Exception as e:
            self._sync_ledger.note_incomplete()
            self.logger.error(f"Could not write the members of group {group_id}: {e}", exc_info=True)
            return False
        self.logger.info(f"Group {group_id} is missing from the listing; wrote its {len(app_users)} current members")
        return True

    async def _process_group(self, group: Dict) -> None:
        """
        Process a single group: fetch members and create AppUserGroup with AppUser objects.

        Args:
            group: Group dictionary from Google Admin API
        """
        try:
            group_id = group.get("email")
            if not group_id:
                self.logger.warning("Skipping group without ID")
                return

            # Create AppUserGroup object
            group_name = group.get("name", "")
            if not group_name:
                group_name = group.get("email", group_id)

            # Convert creation time to epoch milliseconds
            source_created_at = None
            creation_time = group.get("creationTime")
            if creation_time:
                try:
                    source_created_at = parse_timestamp(creation_time)
                except Exception as e:
                    self.logger.warning(f"Failed to parse creation time for group {group_id}: {e}")

            user_group = AppUserGroup(
                source_user_group_id=group_id,
                app_name=self.connector_name,
                connector_id=self.connector_id,
                name=group_name,
                description=group.get("description"),
                source_created_at=source_created_at
            )

            self.logger.debug(f"Fetching members for group: {group.get('name', group_id)}")
            app_users = await self._group_app_users(group_id)

            # Stored even with no direct user members: a group of groups still needs its
            # node, or a file shared with it gets no grant edge and a synced user who
            # reaches it through a nested group is never asked before a delete.
            await self.data_entities_processor.on_new_user_groups([(user_group, app_users)])
            self.logger.debug(f"Processed group '{group_name}' with {len(app_users)} direct user members")

        except Exception as e:
            self.logger.error(f"Error processing group {group.get('id', 'unknown')}: {e}", exc_info=True)
            raise

    async def _group_app_users(self, group_id: str, *, conclusive: bool = False) -> list[AppUser]:
        """The group's users as the directory lists them now, every page and nested group read; raises when
        any page cannot be read, so a partial membership is never taken as the whole. With conclusive, it also
        raises when a page is neither a members list nor the directory's empty answer, or when a member stands
        for a whole domain (CUSTOMER), whose users the directory does not list."""
        # Drive gives the members of a nested group the outer group's access, so the group's users are
        # read with their nested memberships, not only its direct members.
        members = await self._fetch_group_members(group_id, include_derived=True, conclusive=conclusive)
        if conclusive and any(str(m.get("type", "")).upper() == "CUSTOMER" for m in members):
            raise ValueError(f"group {group_id} holds every user of a domain; its users are not listed")

        # Filter to only include user members (skip groups and customers), each once: a user can be a
        # member directly and through a nested group.
        seen_emails: set[str] = set()
        user_members = []
        for m in members:
            email_key = (m.get("email") or "").lower()
            if m.get("type") == "USER" and email_key not in seen_emails and not self._is_inactive_email(email_key):
                seen_emails.add(email_key)
                user_members.append(m)

        # Create AppUser objects for each member
        app_users: List[AppUser] = []
        for member in user_members:
            try:
                member_email = member.get("email", "")
                if not member_email:
                    self.logger.warning(f"Skipping member without email: {member.get('id')}")
                    continue

                # For group members, we may not have full user details
                # Use email as fallback for full_name if not available
                member_id = member.get("id", "")

                # Try to find user in synced users list for full details
                full_name = member_email  # Default to email
                source_created_at_user = None

                # Look up user in synced users if available
                if self.synced_users:
                    for synced_user in self.synced_users:
                        if synced_user.source_user_id == member_id or synced_user.email.lower() == member_email.lower():
                            full_name = synced_user.full_name
                            source_created_at_user = synced_user.source_created_at
                            break

                app_user = AppUser(
                    app_name=self.connector_name,
                    connector_id=self.connector_id,
                    source_user_id=member_id,
                    email=member_email,
                    full_name=full_name,
                    source_created_at=source_created_at_user
                )
                app_users.append(app_user)

                # Directory API reports an out-of-domain member as type USER (its
                # EXTERNAL type is documented "not currently used"), so external
                # members arrive through the same filter as everyone else and are
                # only distinguishable against the synced workspace set.
                self._track_external_collaborator(EntityType.USER, member_email)

            except Exception as e:
                self.logger.error(f"Error processing group member {member.get('id', 'unknown')}: {e}", exc_info=True)
                continue
        return app_users

    async def _fetch_group_members(
        self, group_id: str, *, include_derived: bool = False, conclusive: bool = False
    ) -> List[Dict]:
        """
        Fetch all members of a group with pagination.

        Args:
            group_id: The group ID or email
            include_derived: Also list the members of nested groups
            conclusive: Raise on a page that is neither a members list nor the directory's empty answer,
                instead of taking it as an empty last page

        Returns:
            List of member dictionaries
        """
        members: List[Dict] = []
        page_token: Optional[str] = None

        while True:
            try:
                result = await self.admin_data_source.members_list(
                    groupKey=group_id,
                    includeDerivedMembership=True if include_derived else None,
                    pageToken=page_token,
                    maxResults=200  # Maximum allowed by Google Admin API
                )
                if conclusive and not (
                    isinstance(result, dict) and isinstance(result.get("members"), list)
                    or self._is_empty_members_answer(result)
                ):
                    raise ValueError(f"members.list gave group {group_id} a page that is not a members list")

                page_members = result.get("members", [])
                members.extend(page_members)

                # Check for next page
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            except Exception as e:
                self.logger.error(f"Error fetching members for group {group_id}: {e}", exc_info=True)
                raise

        return members

    def _map_drive_role_to_permission_type(self, role: str) -> PermissionType:
        """
        Map Google Drive permission role to PermissionType enum.

        Args:
            role: Google Drive permission role (owner, organizer, fileOrganizer, writer, commenter, reader)

        Returns:
            PermissionType enum value
        """
        role_lower = role.lower()
        if role_lower in ["owner", "organizer"]:
            return PermissionType.OWNER
        elif role_lower in ["fileorganizer", "writer"]:
            return PermissionType.WRITE
        elif role_lower in ["commenter", "reader"]:
            return PermissionType.READ
        else:
            # Default to read for unknown roles
            self.logger.warning(f"Unknown Google Drive role '{role}', defaulting to READ")
            return PermissionType.READ

    def _map_drive_permission_type_to_entity_type(self, permission_type: str, email: str | None = None) -> EntityType | None:
        """
        Map Google Drive permission type to EntityType enum.

        Args:
            permission_type: Google Drive permission type (user, group, domain, anyone, anyoneWithLink)
            email: Optional email address for additional context

        Returns:
            EntityType enum value, or None for a share with a whole domain, which is not stored as a grant
        """
        perm_type_lower = permission_type.lower()
        if perm_type_lower == "user":
            return EntityType.USER
        elif perm_type_lower == "group":
            return EntityType.GROUP
        elif perm_type_lower == "domain":
            # Not an org grant: the domain may be a partner's, and an org grant reaches every user.
            return None
        else:
            # Default to user for unknown types
            self.logger.warning(f"Unknown Google Drive permission type '{permission_type}', defaulting to USER")
            return EntityType.USER

    async def _fetch_permissions(
        self,
        resource_id: str,
        is_drive: bool = False,
        user_email: Optional[str] = None,
        drive_data_source: GoogleDriveDataSource | None = None,
        *,
        inherited_permissions_disabled: bool = False,
        inherits_from_drive: bool = True,
        can_list_children: bool = False,
        can_share: bool = False,
        item_drive_id: str | None = None,
        item_is_stored: bool = False,
        keep_managers: bool = False,
    ) -> Tuple[List[Permission], bool, List[str]]:
        """
        Fetch all permissions for a Google Drive resource (file or shared drive) with pagination.

        Args:
            resource_id: The file ID or shared drive ID
            is_drive: Whether this is a shared drive (True) or a file (False)
            user_email: Optional user email for fallback permission if access is denied (files only)
            drive_data_source: Optional drive data source to use (if None, uses self.drive_data_source)

        Returns:
            Tuple of (list of Permission objects, whether the permissions were fallback permissions,
            list of user emails that have a direct "file"-type grant per `permissionDetails` - only
            populated for items inside a Shared Drive, since Google omits `permissionDetails` elsewhere)
        """
        await self._load_audience_groups()
        permissions: List[Permission] = []
        direct_permissions: list[Permission] = []
        organizer_permissions: list[Permission] = []
        saw_permission_details = False
        raw_grants: list[dict] = []
        individually_shared_emails: set[str] = set()
        page_token: Optional[str] = None
        anyone_with_link_permission_type: Optional[PermissionType] = None
        source_entries = 0

        # Use provided drive_data_source or fall back to service account's data source
        data_source = drive_data_source if drive_data_source else self.drive_data_source
        if item_drive_id and not is_drive:
            await self._load_listed_shared_drives()
        # Read before any grant is, so an unreadable restriction fails the item and keeps what is stored.
        restrict, allowed_email = await self._restriction_filter(
            resource_id if is_drive else item_drive_id, is_drive=is_drive
        )
        # Not on a drive itself, nor in another organization's shared drive: its audience is not this account's.
        audiences_apply = not is_drive and not (item_drive_id and item_drive_id not in self._listed_shared_drive_ids)

        while True:
            try:
                # Build permissions_list parameters
                params = {
                    "fileId": resource_id,
                    "pageSize": 100,  # Maximum allowed by Google Drive API
                    "pageToken": page_token,
                    "supportsAllDrives": True,
                    # nextPageToken must be asked for: a partial response leaves out every field it does not
                    # name, and without it only the first page of a long list was ever read.
                    "fields": "nextPageToken, permissions(id, displayName, type, role, domain, emailAddress, "
                              "deleted, allowFileDiscovery, permissionDetails, view)"
                }

                # Only use domain admin access for shared drives
                if is_drive:
                    params["useDomainAdminAccess"] = True

                result = await data_source.permissions_list(**params)

                permissions_data = result.get("permissions", [])
                source_entries += len(permissions_data)
                if audiences_apply and any(
                    p.get("type") == "domain" and p.get("allowFileDiscovery") is True for p in permissions_data
                ):
                    # A failed read fails the item, which keeps what is stored. Not as an HttpError: a refused
                    # domain list is not a refused permission list.
                    try:
                        await self._workspace_domains()
                    except HttpError as e:
                        raise RuntimeError(f"The Workspace domains could not be read: {e}") from e
                    sole = None if item_drive_id or page_token or result.get("nextPageToken") else _sole_domain_share(permissions_data)
                    if sole and sole[0] in self._account_domains:
                        # A file that can ask Google how far a share with its domain reaches (`_domain_reach`).
                        _add_reach_candidate(
                            self._reach_candidates.setdefault(sole[0], []), {"file_id": resource_id, "owners": sorted(sole[1])}
                        )
                if audiences_apply and (missing := {
                    g for p in permissions_data if not p.get("deleted") and (g := self._discoverable_audience(p))
                } - self._audience_groups):
                    # Written without it, the item would lose the grant for good once its change is passed.
                    raise RuntimeError(f"Audience groups {sorted(missing)} are not stored yet; the item is read again next run")

                raw_grants.extend(permissions_data)
                # Process each permission
                for perm_data in permissions_data:
                    try:
                        # Skip deleted permissions for files, but include them for drives
                        if perm_data.get("deleted", False):
                            continue
                        # A limited folder lists the people its limit cut out with view "metadata": they see its
                        # name, not its content ("the item is visible only to the metadata view because it has
                        # limited access", https://developers.google.com/workspace/drive/api/reference/rest/v3/permissions;
                        # https://developers.google.com/workspace/drive/api/guides/limited-expansive-access).
                        if perm_data.get("view") == "metadata":
                            continue

                        role = perm_data.get("role", "reader")
                        perm_type = perm_data.get("type", "user")

                        permission_type = self._map_drive_role_to_permission_type(role)

                        # Link sharing names no grantee, so it is not stored as a
                        # grant. It still becomes a direct grant for the syncing
                        # user, below.
                        is_anyone = perm_type.lower() in ("anyone", "anyonewithlink", "anyone_with_link")
                        if is_anyone:
                            anyone_with_link_permission_type = permission_type

                        # A discoverable share is found in Drive search by its whole audience, so it is a grant
                        # to the audience's people (a group); a link-only one is found by nobody.
                        audience = self._discoverable_audience(perm_data) if audiences_apply else None
                        if audience:
                            entity_type = EntityType.GROUP
                            email = audience
                        else:
                            if is_anyone:
                                continue
                            entity_type = self._map_drive_permission_type_to_entity_type(perm_type)
                            if entity_type is None:
                                continue
                            email = perm_data.get("emailAddress")
                        external_id = perm_data.get("id")
                        if entity_type == EntityType.USER and self._is_inactive_email(email):
                            continue

                        # Create permission object
                        permission = Permission(
                            email=email if entity_type == EntityType.USER else None,
                            external_id=email if entity_type == EntityType.GROUP else external_id,
                            type=permission_type,
                            entity_type=entity_type
                        )
                        permissions.append(permission)
                        directness = permission_is_direct(perm_data)
                        if directness is not None:
                            saw_permission_details = True
                        if directness is not False:
                            direct_permissions.append(permission)
                        if is_drive_organizer(perm_data):
                            organizer_permissions.append(permission)

                        self._track_external_collaborator(entity_type, email)

                        # A "file"-type entry means this user was granted access on an item, as
                        # opposed to Shared Drive membership ("member"); inherited ones were
                        # granted on a parent folder, not on this item.
                        permission_details = perm_data.get("permissionDetails") or []
                        if entity_type == EntityType.USER and email and any(
                            isinstance(detail, dict)
                            and detail.get("permissionType") == "file"
                            and detail.get("inherited") is False
                            for detail in permission_details
                        ):
                            individually_shared_emails.add(email)

                    except Exception as e:
                        resource_type = "drive" if is_drive else "file"
                        self.logger.error(
                            f"Error processing permission {perm_data.get('id', 'unknown')} for {resource_type} {resource_id}: {e}",
                            exc_info=True
                        )
                        continue

                # Check for next page
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            except HttpError as http_error:
                # For drives, always raise the error
                if is_drive:
                    resource_type = "drive"
                    self.logger.error(f"Error fetching permissions for {resource_type} {resource_id}: {http_error}", exc_info=True)
                    raise

                # A refusal that lasts (this user may open the file but not read its sharing) leaves the
                # grant this user demonstrably has. A rate limit or an outage is not an empty ACL: it is
                # raised, so the item is not written without its grants and is read again next run.
                if http_error.resp.status == HttpStatusCode.FORBIDDEN.value and not (
                    drive_error_reasons(http_error) & (QUOTA_403_REASONS | APP_WIDE_403_REASONS)
                ):
                    # A user who can only see a limited-access folder has no content access, and the grant would
                    # pass to its children.
                    if user_email and not (inherited_permissions_disabled and not can_list_children):
                        self.logger.info(
                            f"Added single user permission for file {resource_id}: {user_email}"
                        )
                        return (
                            await restrict([Permission(email=user_email, type=PermissionType.READ, entity_type=EntityType.USER)]),
                            True,
                            [],
                        )
                    return ([], True, [])
                self.logger.error(f"Error fetching permissions for file {resource_id}: {http_error}")
                raise
            except Exception as e:
                resource_type = "drive" if is_drive else "file"
                self.logger.error(f"Error fetching permissions for {resource_type} {resource_id}: {e}")
                raise

        # A successful but empty ACL means this user cannot enumerate permissions: a
        # viewer on a shared drive item gets 200 with an empty list rather than the 403
        # handled above. Record the access they demonstrably have instead of leaving a
        # record nobody can see. is_fallback=True keeps this from replacing a real ACL
        # that another user's sync already learned.
        # A user who can change the item's sharing can read it, and its list is never empty, so a list the source
        # answered with no entries is not a list: failing the item keeps the grants stored and reads it again next
        # run. Entries the connector left out itself (a suspended owner, a link share) are an answer, not this case.
        # A My Drive item's list always names its owner, so an empty one is not a list either: only a shared drive
        # item answers its readers with no entries. Taken as the fallback for a stored item, it kept a just-removed
        # grant; a new item has nothing stored to keep, so it still gets the reader's grant.
        # shortcut: a refusal (403) from such a user is still taken as ordinary, upgrade if one is seen to hide a revoke.
        if not permissions and not source_entries and (can_share or (item_is_stored and not (is_drive or item_drive_id))):
            raise _EmptyPermissionList(
                f"Empty permission list for {resource_id}, from a user who can share it or for a stored My Drive item"
            )
        if not permissions and inherited_permissions_disabled and not can_list_children:
            return ([], True, [])
        if not permissions and user_email:
            self.logger.info(
                f"Empty permission list for file {resource_id}; "
                f"falling back to read access for {user_email}"
            )
            return (
                await restrict([Permission(
                    email=user_email,
                    type=anyone_with_link_permission_type or PermissionType.READ,
                    entity_type=EntityType.USER,
                )]),
                True,
                [e for e in individually_shared_emails if allowed_email(e)],
            )

        stored = grants_to_store(
            permissions,
            direct_permissions,
            saw_permission_details=saw_permission_details,
            inherited_permissions_disabled=inherited_permissions_disabled,
            is_drive=is_drive,
            organizer_permissions=organizer_permissions,
            inherits_from_drive=inherits_from_drive,
            keep_managers=keep_managers,
        )
        # The syncing user may reach the item only through the link (or a group), so add
        # their grant to the list that was read rather than replacing it. Not for a member of the
        # item's drive, whose access comes from the drive through the folders above: a grant of
        # their own would outlast a limited folder that cuts them out.
        if anyone_with_link_permission_type is not None and user_email and not any(
            (perm.email or "").lower() == user_email.lower() for perm in stored
        ) and not (
            item_drive_id and inherits_from_drive and not is_drive and item_drive_id in self._listed_shared_drive_ids
            and await self._is_drive_member(item_drive_id, user_email)
        ):
            stored = [*stored, Permission(
                email=user_email,
                type=anyone_with_link_permission_type,
                entity_type=EntityType.USER,
            )]
        return (
            DrivePermissionBatch(
                await restrict(stored),
                saw_permission_details=bool(saw_permission_details and not is_drive and inherits_from_drive),
                user_grants=raw_grants,
                grant_details_seen=saw_permission_details,
                allowed_email=allowed_email,
            ),
            False,
            [e for e in individually_shared_emails if allowed_email(e)],
        )

    async def _permissions_as_owner(
        self, file_id: str, metadata: dict, user_email: str | None, *, limited_access: bool
    ) -> tuple[list[Permission], bool, list[str]] | None:
        """A My Drive item's list read as its owner, for a reader who got an empty one: the owner can always read
        its sharing ("Can access detailed file permissions", owner: Yes,
        https://developers.google.com/workspace/drive/api/guides/ref-roles). None when the owner is the reader, is
        not an active user of this Workspace, or cannot be asked."""
        owner = next(
            (o.get("emailAddress", "").lower() for o in metadata.get("owners") or [] if o.get("emailAddress")), ""
        )
        by_email = {u.email.lower(): u for u in self.synced_users if u.email and u.is_active}
        if not owner or owner == (user_email or "").lower() or owner not in by_email:
            return None
        source = await self._build_user_drive_data_source(by_email[owner])
        try:
            read = await self._fetch_permissions(
                file_id, is_drive=False, user_email=user_email, drive_data_source=source,
                inherited_permissions_disabled=limited_access, can_share=True, item_is_stored=True,
            )
        except _EmptyPermissionList:
            return None
        except HttpError as e:
            if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                return None
            raise
        return None if read[1] else read

    async def _proven_grants_after_held_runs(
        self, file_id: str, metadata: dict, user_email: str | None
    ) -> tuple[list[Permission], bool, list[str]] | None:
        """Count a run in which a stored My Drive item's list came back empty (once per run). After MAX_HELD_RUNS
        such runs its list is what can be proven, its owner and the reader who opened it, so a grant removed
        meanwhile does not stay for good. None until then: the item fails and keeps what is stored."""
        async with self._empty_list_lock:
            runs = await self._load_empty_list_runs()
            if file_id not in self._empty_list_counted:
                self._empty_list_counted.add(file_id)
                runs[file_id] = runs.get(file_id, 0) + 1
                await self._save_empty_list_runs(runs)
            if runs.get(file_id, 0) < MAX_HELD_RUNS:
                return None
        # A suspended owner keeps no grant: their access was taken off when they were suspended.
        proven = [
            Permission(email=o["emailAddress"], type=PermissionType.OWNER, entity_type=EntityType.USER)
            for o in metadata.get("owners") or []
            if o.get("emailAddress") and not self._is_inactive_email(o["emailAddress"])
        ]
        # Every reader who opened it this run, not only this one: each read replaces the stored list.
        readers = self._empty_list_readers.setdefault(file_id, set())
        # A limited folder its reader cannot list the children of shows them its name, not its content
        # (https://developers.google.com/workspace/drive/api/guides/limited-expansive-access): no grant.
        metadata_only = bool(metadata.get("inheritedPermissionsDisabled")) and not (
            (metadata.get("capabilities") or {}).get("canListChildren")
        )
        if user_email and not metadata_only:
            readers.add(user_email.lower())
        owners = {(p.email or "").lower() for p in proven}
        proven += [
            Permission(email=email, type=PermissionType.READ, entity_type=EntityType.USER)
            for email in sorted(readers - owners)
        ]
        self.logger.warning(
            f"The permission list of {file_id} came back empty {MAX_HELD_RUNS} runs in a row; only its owner and its "
            "reader keep access until a list can be read"
        )
        # Read again by id next run, until a real list is read; not a failure, so the feed moves on.
        if (failed := _failed_items.get()) is not None:
            failed.add(file_id)
        return DrivePermissionBatch(proven, saw_permission_details=False), False, []

    async def _load_empty_list_runs(self) -> dict[str, int]:
        if self._empty_list_runs is None:
            stored = await self.drive_delta_sync_point.read_sync_point(EMPTY_LIST_RUNS_SYNC_POINT_KEY) or {}
            try:
                runs = json.loads(stored.get("runs") or "{}")
            except ValueError:
                runs = {}
            self._empty_list_runs = {str(k): int(v) for k, v in runs.items()} if isinstance(runs, dict) else {}
        return self._empty_list_runs

    async def _save_empty_list_runs(self, runs: dict[str, int]) -> None:
        await self.drive_delta_sync_point.update_sync_point(
            EMPTY_LIST_RUNS_SYNC_POINT_KEY, {"runs": json.dumps(runs, sort_keys=True)}
        )

    async def _forget_empty_list_runs(self, file_id: str) -> None:
        async with self._empty_list_lock:
            # A later empty list in this run counts again, from nothing.
            self._empty_list_counted.discard(file_id)
            self._empty_list_readers.pop(file_id, None)
            runs = await self._load_empty_list_runs()
            if runs.pop(file_id, None) is not None:
                await self._save_empty_list_runs(runs)

    async def _drive_restrictions_of(self, drive_id: str) -> dict[str, bool]:
        """The restrictions of one of this domain's shared drives. A drive whose listing carried none is asked
        for directly; a failed read raises rather than reading as unrestricted.

        An answer with no restrictions object is unknown, never unrestricted, whatever is stored: the drive is read
        as restricted in every way that only narrows access, for this run alone, and the run is reported incomplete.
        _reconcile_drive_restrictions makes those limits reach every item and marks the drive."""
        if drive_id not in self._drive_restrictions:
            got = await self.drive_data_source.drives_get(
                driveId=drive_id, useDomainAdminAccess=True, fields="id,restrictions"
            )
            restrictions = got.get("restrictions")
            if isinstance(restrictions, dict):
                self._drive_restrictions[drive_id] = self._restriction_flags(restrictions)
            else:
                self._sync_ledger.note_incomplete()
                self._assumed_restrictions.add(drive_id)
                self.logger.warning(
                    f"{len(self._assumed_restrictions)} shared drive(s) answered without restrictions: read as "
                    "restricted this run, listed in full on the next answer that has them"
                )
                self._drive_restrictions[drive_id] = dict.fromkeys(DRIVE_RESTRICTION_FLAGS, True)
        return self._drive_restrictions[drive_id]

    @staticmethod
    def _restriction_flags(restrictions: object) -> dict[str, bool]:
        source = restrictions if isinstance(restrictions, dict) else {}
        return {flag: bool(source.get(flag)) for flag in DRIVE_RESTRICTION_FLAGS}

    async def _restriction_filter(
        self, drive_id: str | None, *, is_drive: bool
    ) -> tuple[Callable[[list[Permission]], Awaitable[list[Permission]]], Callable[[str], bool]]:
        """How a shared drive's restrictions narrow the grants written for it or an item in it, as
        (restrict a list of grants, whether a user's email may stay).

        driveMembersOnly: only members of the drive read its items, whoever an item is shared with.
        domainUsersOnly: only people of the drive's domains read the drive or its items.
        Both limit access that already exists, so they apply to stored shares as well as new ones.
        The drive's own grants are its members, so driveMembersOnly leaves them alone.
        A group is kept whole only if every person in it passes; otherwise it is replaced by grants for the
        people who do. When unsure (a group the directory cannot list), access is hidden, and a warning names it.
        """
        async def keep_all(perms: list[Permission]) -> list[Permission]:
            return perms

        # shortcut: a drive outside this domain's listing (shared in from another organization) is not read, since
        # domain-admin access cannot ask for its restrictions; upgrade by reading them as the syncing user.
        if not drive_id or drive_id not in self._listed_shared_drive_ids:
            return keep_all, lambda _e: True
        restrictions = await self._drive_restrictions_of(drive_id)
        members_only = restrictions["driveMembersOnly"] and not is_drive
        domain_only = restrictions["domainUsersOnly"]
        if not (members_only or domain_only):
            return keep_all, lambda _e: True
        users, groups = await self._drive_member_principals(drive_id) if members_only else (set(), set())
        domains = await self._workspace_domains() if domain_only else set()

        def domain_ok(email: str) -> bool:
            return not domain_only or email.rpartition("@")[2] in domains

        def email_ok(email: str) -> bool:
            email = email.lower()
            return (not members_only or email in users) and domain_ok(email)

        async def restrict(perms: list[Permission]) -> list[Permission]:
            out: list[Permission] = []
            seen: set[tuple[str, str]] = set()
            for p in perms:
                if _is_audience_group(p.external_id):
                    # Its people are the account's own, so a domain restriction keeps it; a members-only
                    # drive is read by its members alone.
                    if not members_only:
                        out.append(p)
                    continue
                if p.entity_type != EntityType.GROUP:
                    if email_ok(p.email or ""):
                        out.append(p)
                    continue
                group = (p.external_id or "").lower()
                if not domain_ok(group):
                    continue
                if not domain_only and group in groups:
                    out.append(p)  # a member group: its people are members of the drive by definition
                    continue
                people = await self._group_member_emails(group)
                if people is None:
                    if (drive_id, group) not in self._warned_groups:
                        self._warned_groups.add((drive_id, group))
                        self.logger.warning(
                            f"Shared drive {drive_id} is restricted and the members of {group} cannot be listed; "
                            f"access through {group} is hidden until they can be"
                        )
                        await self._mark_drive_hidden_group(drive_id, group)
                    continue
                await self._note_group_people(drive_id, group, people)
                # A member group's people are drive members whoever the directory lists them as.
                passing = sorted(e for e in people if domain_ok(e) and (group in groups or not members_only or e in users))
                if len(passing) == len(people):
                    out.append(p)
                    continue
                for email in passing:
                    if (email, p.type.value) not in seen:
                        seen.add((email, p.type.value))
                        out.append(Permission(email=email, type=p.type, entity_type=EntityType.USER))
            return out

        return restrict, email_ok

    async def _workspace_domains(self) -> set[str]:
        """The verified domains of the Workspace account: primary, secondary and their aliases. A failed read
        raises, so nothing is cut on a guess."""
        if self._account_domains is None:
            result = await self.admin_data_source.domains_list(customer="my_customer")
            found: set[str] = set()
            for domain in result.get("domains") or []:
                if domain.get("verified"):
                    found.add(str(domain.get("domainName", "")).lower())
                found |= {
                    str(alias.get("domainAliasName", "")).lower()
                    for alias in domain.get("domainAliases") or []
                    if alias.get("verified")
                }
            found.discard("")
            if not found:
                raise ValueError("The Workspace domains could not be read")
            self._account_domains = found
        return self._account_domains

    async def _drive_member_principals(self, drive_id: str) -> tuple[set[str], set[str]]:
        """Emails of the people who are members of a shared drive, directly or through a member group, and of
        the member groups. A member group the directory cannot list adds nobody, with a warning."""
        if drive_id not in self._drive_principals:
            users, groups = await self._drive_direct_members(drive_id)
            for group in sorted(groups):
                members = await self._group_member_emails(group)
                if members is None:
                    self.logger.warning(
                        f"Shared drive {drive_id} is restricted to its members and the members of {group} cannot be "
                        f"listed; people who are members only through {group} lose their direct shares until they can be"
                    )
                    await self._mark_drive_hidden_group(drive_id, group)
                    continue
                await self._note_group_people(drive_id, group, members)
                users |= members
            self._drive_principals[drive_id] = (users, groups)
        return self._drive_principals[drive_id]

    async def _reconcile_drive_restrictions(self, drive: dict) -> None:
        """A drive whose restrictions differ from the ones its items were last synced under is listed again in
        full for every user: a change feed reports no change on an item whose share a restriction now cuts
        or restores. The new restrictions are remembered only once that is done, so a failure repeats it.

        Assumed restrictions (an answer without them) are never saved. The first run that assumes them reads the
        drive again under them, so they reach every item, and marks it; later runs that still assume them keep the
        tokens. The first answer that has them lists the drive again because of the mark."""
        drive_id = drive.get("id")
        if not drive_id:
            return
        if isinstance(drive.get("restrictions"), dict):
            self._drive_restrictions[drive_id] = self._restriction_flags(drive["restrictions"])
        now = await self._drive_restrictions_of(drive_id)
        key = f"{DRIVE_RESTRICTIONS_SYNC_POINT_PREFIX}{drive_id}"
        stored = await self.drive_delta_sync_point.read_sync_point(key)
        assumed = bool((stored or {}).get(DRIVE_RESTRICTIONS_ASSUMED))
        if drive_id in self._assumed_restrictions:
            if not assumed:
                await self._read_drive_again(drive_id, reseed=True)
                # Marked only once the tokens are gone, so a failure in between reads it again next run.
                await self.drive_delta_sync_point.update_sync_point(key, {DRIVE_RESTRICTIONS_ASSUMED: True})
            return
        hidden = [str(g) for g in ((stored or {}).get("hidden_groups") or [])]
        seen = dict(str(e).rpartition("|")[::2] for e in ((stored or {}).get("group_hashes") or []))
        relist = assumed or now != self._restriction_flags(stored)
        for group in hidden:
            if relist:
                break
            # Relist only when it can help: a group hidden earlier can be read now.
            relist = await self._group_member_emails(group) is not None
        # The limits changed or a hidden group can be read: a file shared out of the drive with someone who is not a
        # member reaches them only through their own shared-with-me listing, which no change feed reports again.
        reseed = relist
        # Who is a member at all: a person who leaves a members-only drive keeps no access through a share of their
        # own ("Whether access to items inside this shared drive is restricted to its members",
        # https://developers.google.com/workspace/drive/api/reference/rest/v3/drives), and the drive's change log
        # records only "removal of a member", not its items
        # (https://developers.google.com/workspace/drive/api/guides/about-changes). The member list read here, users
        # and member groups, is the one remembered, so a change after it is caught by the next run; a drive without a
        # remembered list (written before it was kept) is read again once.
        membership = None
        if now.get("driveMembersOnly"):
            users, groups = await self._drive_direct_members(drive_id)
            membership = self._people_digest(users | {f"group:{g}" for g in groups})
            relist = relist or seen.get(DRIVE_DIRECT_MEMBERS_MARK) != membership
        for group, digest in seen.items():
            if relist:
                break
            if group == DRIVE_DIRECT_MEMBERS_MARK:
                continue
            # The grants written for the drive depend on who is in these groups. One that cannot be read now has
            # changed too: the relist hides it, and it is then remembered as hidden, so this happens once.
            people = await self._group_member_emails(group)
            relist = people is None or self._people_digest(people) != digest
        if not relist:
            self._hidden_groups[drive_id] = set(hidden)
            self._group_digests[drive_id] = seen
            return
        await self._read_drive_again(drive_id, reseed=reseed)
        if any(now.values()) and not await self._drive_has_synced_member(drive_id):
            # Nobody synced lists the drive again, so its stored items get the new limits here; a failure raises
            # before the new restrictions are saved, so the next run tries again.
            await self._apply_limits_to_stored_items(drive_id)
        digests = {DRIVE_DIRECT_MEMBERS_MARK: membership} if membership else {}
        await self.drive_delta_sync_point.update_sync_point(
            key,
            {
                **now, "hidden_groups": [], "group_hashes": [f"{g}|{d}" for g, d in digests.items()],
                DRIVE_RESTRICTIONS_ASSUMED: False,
            },
        )
        self._hidden_groups[drive_id] = set()
        self._group_digests[drive_id] = digests

    async def _apply_limits_to_stored_items(self, drive_id: str) -> None:
        """Apply a shared drive's limits to the stored grants of each of its items (`_drop_grants_the_drive_keeps_out`),
        for a drive no synced user lists again."""
        after: str | None = None
        while True:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, drive_id, limit=FILTER_CLEANUP_PAGE_SIZE, after_key=after
            )
            for record in page:
                if not record.is_placeholder:
                    await self._drop_grants_the_drive_keeps_out(record, drive_id)
            if len(page) < FILTER_CLEANUP_PAGE_SIZE:
                break
            after = page[-1].id

    async def _drop_grants_the_drive_keeps_out(self, record: Record, drive_id: str | None) -> None:
        """An item whose sharing the reader cannot see keeps its stored grants, but its drive's limits still apply to
        them, as `_restriction_filter` applies them to a list read in full: a person the drive keeps out loses their
        grant, and a group or audience it keeps out loses its grant, a group being replaced by grants for those of its
        people who pass, each with the group's stored role."""
        if not drive_id or drive_id not in self._listed_shared_drive_ids:
            return
        if not any((await self._drive_restrictions_of(drive_id)).values()):
            return
        restrict, may_stay = await self._restriction_filter(drive_id, is_drive=False)
        user_roles, group_roles = await self.data_entities_processor.get_roles_on_record(record.id)
        for email in list(user_roles):
            if not may_stay(email):
                await self.data_entities_processor.delete_principal_permission_from_record(
                    record.id, email, self.connector_id
                )
                del user_roles[email]
        held = [
            Permission(external_id=group_id, email=group_id, type=PermissionType(role), entity_type=EntityType.GROUP)
            for group_id, role in group_roles.items()
        ]
        kept = await restrict(held)
        kept_groups = {p.external_id for p in kept if p.entity_type == EntityType.GROUP}
        # A person has one edge and a grant replaces it, so each gets only their highest role from the split groups,
        # and only when it is above the role they already hold.
        best: dict[str, Permission] = {}
        for p in kept:
            email = (p.email or "").lower()
            if p.entity_type != EntityType.GROUP and _role_rank(p) > _role_rank(best.get(email), user_roles.get(email)):
                best[email] = p
        if best:
            await self.data_entities_processor.add_permission_to_record(record, list(best.values()))
            _note_grants(best.values())
        for group in held:
            if group.external_id not in kept_groups:
                await self.data_entities_processor.delete_group_permission_from_record(
                    record.id, group.external_id, self.connector_id
                )

    @staticmethod
    def _track_failed_items() -> set[str]:
        """Start collecting the ids of the items that fail in the listing this task reads next."""
        failed: set[str] = set()
        _failed_items.set(failed)
        return failed

    async def _fetch_failed_items(self, ids: list[str], source: GoogleDriveDataSource) -> list[dict]:
        """The items a listing failed on, fetched again by id as the same user. One that is gone or out of their
        reach is dropped, since their change feed reports that; one in the trash is deleted if it was ever written,
        and never written now; one that fails again is kept to retry."""
        found: list[dict] = []
        for file_id in ids:
            try:
                metadata = await source.files_get(
                    fileId=file_id, supportsAllDrives=True, fields=DRIVE_WORKSPACE_FILE_GET_FIELDS
                )
            except HttpError as e:
                if e.resp.status == HttpStatusCode.NOT_FOUND.value:
                    continue
                reasons = ", ".join(sorted(drive_error_reasons(e))) or "no reason given"
                self.logger.warning(
                    f"Reading a failed item again by id failed (HTTP {e.resp.status}: {reasons}); it is read again "
                    "next run"
                )
                self._sync_ledger.fail_item(file_id)
                if (failed := _failed_items.get()) is not None:
                    failed.add(file_id)
                continue
            if metadata.get("trashed"):
                await self._delete_gone_item(file_id)
                continue
            found.append(metadata)
        return found

    def _too_many_failed(self, failed: set[str]) -> bool:
        if failed:
            self.logger.warning(f"{len(failed)} item(s) could not be read; they are read again on the next runs")
        return len(failed) > MAX_FAILED_ITEMS

    async def _failed_ids_to_carry(
        self, user: AppUser, failed: set[str], *, relisted: bool
    ) -> tuple[list[str], list[str] | None]:
        """The ids the user's next run reads again by id, at most MAX_FAILED_ITEMS: those waiting from earlier runs
        first, then this run's. The rest wait on the user's queue, so every one is read in turn and the feed's
        position is never given up for them. A full listing (relisted) has just read everything waiting.

        Returns those ids for the checkpoint, and the queue to keep once the checkpoint has them (None: no queue).
        Until then the queue holds every id, so a checkpoint write that fails loses none; one read twice is only
        read again."""
        key = self._feed_queue_key(user)
        waiting = await self._read_id_queue(key)
        ordered = list(dict.fromkeys([*([] if relisted else waiting), *sorted(failed)]))
        if not waiting and len(ordered) <= MAX_FAILED_ITEMS:
            return ordered, None
        if len(ordered) > MAX_FAILED_ITEMS:
            self.logger.warning(
                f"{len(ordered)} items of user {user.source_user_id} are to be read again by id; {MAX_FAILED_ITEMS} a "
                "run, in turn"
            )
        if ordered != waiting:
            await self._write_id_queue(key, ordered)
        return ordered[:MAX_FAILED_ITEMS], ordered[MAX_FAILED_ITEMS:]

    async def _trim_feed_queue(self, user: AppUser, rest: list[str] | None) -> None:
        """After the checkpoint has the ids it reads next: the queue keeps only the rest."""
        if rest is not None:
            await self._write_id_queue(self._feed_queue_key(user), rest)

    @staticmethod
    def _feed_queue_key(user: AppUser) -> str:
        return f"{FEED_FAILED_QUEUE_SYNC_POINT_PREFIX}{user.source_user_id}"

    async def _read_id_queue(self, key: str) -> list[str]:
        first = await self.drive_delta_sync_point.read_sync_point(key) or {}
        ids = [str(i) for i in first.get("ids") or []]
        gen = int(first.get("gen") or 0)
        for part in range(1, int(first.get("parts") or 1)):
            doc = await self.drive_delta_sync_point.read_sync_point(f"{key}_g{gen}_part{part}") or {}
            ids.extend(str(i) for i in doc.get("ids") or [])
        return ids

    async def _write_id_queue(self, key: str, ids: list[str]) -> None:
        """A new queue's parts go on keys of a new generation, which the first key names only in its own single
        write: until that write, the first key still reads the earlier queue whole."""
        first = await self.drive_delta_sync_point.read_sync_point(key) or {}
        old_gen, old_parts = int(first.get("gen") or 0), int(first.get("parts") or 1)
        gen = old_gen + 1
        chunks = [ids[i:i + MAX_FAILED_ITEMS] for i in range(0, len(ids), MAX_FAILED_ITEMS)] or [[]]
        for part, chunk in enumerate(chunks[1:], 1):
            await self.drive_delta_sync_point.update_sync_point(f"{key}_g{gen}_part{part}", {"ids": chunk})
        await self.drive_delta_sync_point.update_sync_point(key, {"ids": chunks[0], "parts": len(chunks), "gen": gen})
        for part in range(1, old_parts):  # no longer read; a failure leaves a key nothing reads
            with contextlib.suppress(Exception):
                await self.drive_delta_sync_point.delete_sync_point(f"{key}_g{old_gen}_part{part}")

    async def _keep_failed_items(self, key: str, failed: set[str]) -> bool:
        """False when too many items failed to keep by id: the checkpoint is then dropped, and its listing is read
        again in full next run."""
        if not self._too_many_failed(failed):
            return True
        await self.drive_delta_sync_point.delete_sync_point(key)
        return False

    def _reseed_fields(self, failed: set[str], *, asked: bool) -> dict[str, object]:
        """What a complete shared-with-me read saves on the user's checkpoint. While an item failed the mark is set:
        the next runs read those items again by id, or the whole listing past the cap."""
        if not (asked or failed):
            return {}
        if self._too_many_failed(failed):
            return {RESEED_SHARED_WITH_ME: True, FAILED_ITEMS: []}
        if failed:
            return {RESEED_SHARED_WITH_ME: True, FAILED_ITEMS: sorted(failed)}
        return {RESEED_SHARED_WITH_ME: False, FAILED_ITEMS: []}

    async def _read_drive_again(self, drive_id: str, *, reseed: bool) -> None:
        """Every synced user lists the drive from the start. With reseed, each also reads the files shared with them
        again before their own token moves on: a file shared out of the drive with someone who is not a member
        reaches them only that way, and no change feed reports it when the drive's limits change. Their token is
        kept, so removals their feed reports still apply."""
        for user in self.synced_users:
            key = generate_record_sync_point_key(RecordType.DRIVE.value, "drives", f"{user.source_user_id}_{drive_id}")
            stored = await self.drive_delta_sync_point.read_sync_point(key) or {}
            await self.drive_delta_sync_point.delete_sync_point(key)
            # Only a dropped token loses removals; a check still owed from an earlier relist is kept.
            if stored.get("pageToken") or stored.get(DRIVE_RELISTED):
                await self.drive_delta_sync_point.update_sync_point(key, {DRIVE_RELISTED: True})
            if reseed:
                # Cost: one shared-with-me listing per synced user, on a change of the limits, which is rare. Ids
                # left to retry are dropped: only a whole listing answers for a change of the limits.
                await self.drive_delta_sync_point.update_sync_point(
                    generate_record_sync_point_key(RecordType.DRIVE.value, "users", user.source_user_id),
                    {RESEED_SHARED_WITH_ME: True, FAILED_ITEMS: []},
                )

    async def _check_unseen_after_relist(
        self, drive_id: str, user: AppUser, source: GoogleDriveDataSource
    ) -> None:
        """After a complete listing of a shared drive whose token a relist dropped, check each stored item of the drive
        this run did not see as a removal (`_apply_shared_drive_removal`, which asks the drive's members, the record's
        holders and its audience whether anyone still opens it): a file deleted after the dropped token was issued is
        reported by no feed now. Once a drive a run. A failure raises, so the token is not saved and the next run
        lists the drive and checks again."""
        if drive_id in self._relist_checked:
            return
        after: str | None = None
        while True:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, drive_id, limit=FILTER_CLEANUP_PAGE_SIZE, after_key=after
            )
            for record in page:
                if not record.is_placeholder and record.external_record_id not in self._sync_ledger.seen:
                    try:
                        settled = await self._apply_shared_drive_removal(
                            record.external_record_id, user, drive_id, source, ask_audience=True
                        )
                    except _RemovalUndecided:  # nobody asked answered: a later run asks again, the listing is done
                        settled = _Settled.UNDECIDED
                    if settled is _Settled.UNDECIDED:  # checked again on later runs, as an undecided removal is
                        await self._park_undecided_removal(
                            self._undecided_key(user, drive_id), f"{record.external_record_id}:{drive_id}"
                        )
            if len(page) < FILTER_CLEANUP_PAGE_SIZE:
                break
            after = page[-1].id
        self._relist_checked.add(drive_id)

    async def _drive_direct_members(self, drive_id: str) -> tuple[set[str], set[str]]:
        """The emails of a shared drive's member users and of its member groups, as its permission list names them."""
        users: set[str] = set()
        groups: set[str] = set()
        for permission in await self._drive_acl(drive_id):
            if permission.entity_type == EntityType.USER and permission.email:
                users.add(permission.email.lower())
            elif permission.entity_type == EntityType.GROUP and permission.external_id:
                groups.add(permission.external_id.lower())
        return users, groups

    @staticmethod
    def _people_digest(people: set[str]) -> str:
        return hashlib.sha256("\n".join(sorted(people)).encode()).hexdigest()[:16]

    async def _load_group_marks(self, drive_id: str) -> None:
        """The marks stored for a drive this run has not read them for (a reindex on a fresh instance), so saving
        one keeps the others."""
        if drive_id in self._group_digests:
            return
        stored = await self.drive_delta_sync_point.read_sync_point(f"{DRIVE_RESTRICTIONS_SYNC_POINT_PREFIX}{drive_id}") or {}
        self._hidden_groups[drive_id] = {*self._hidden_groups.get(drive_id, ()), *map(str, stored.get("hidden_groups") or [])}
        self._group_digests[drive_id] = dict(str(e).rpartition("|")[::2] for e in stored.get("group_hashes") or [])

    async def _save_group_marks(self, drive_id: str) -> None:
        # Flat lists of strings: the graph stores refuse nested maps.
        await self.drive_delta_sync_point.update_sync_point(
            f"{DRIVE_RESTRICTIONS_SYNC_POINT_PREFIX}{drive_id}",
            {
                "hidden_groups": sorted(self._hidden_groups.get(drive_id, ())),
                "group_hashes": sorted(f"{g}|{d}" for g, d in self._group_digests.get(drive_id, {}).items()),
            },
        )

    async def _mark_drive_hidden_group(self, drive_id: str, group: str) -> None:
        """Grants were written with a group the directory could not list hidden. The change feed will not
        report those items again once it can, so the group is remembered and the drive is listed in full on
        the run that finds it readable."""
        await self._load_group_marks(drive_id)
        hidden = self._hidden_groups.setdefault(drive_id, set())
        if group not in hidden:
            hidden.add(group)
            await self._save_group_marks(drive_id)

    async def _note_group_people(self, drive_id: str, group: str, people: set[str]) -> None:
        """The grants written for a restricted drive depend on who is in the groups consulted. The change
        feed reports nothing when a group changes, so the people are remembered and the drive is listed in
        full on the run that finds them different."""
        await self._load_group_marks(drive_id)
        digests = self._group_digests.setdefault(drive_id, {})
        digest = self._people_digest(people)
        if digests.get(group) != digest:
            digests[group] = digest
            await self._save_group_marks(drive_id)

    async def _create_and_sync_shared_drive_record_group(self, drive: Dict) -> None:
        """
        Create and sync a record group for a single shared drive.

        Args:
            drive: Drive dictionary from Google Drive API
        """
        try:
            drive_id = drive.get("id")
            if not drive_id:
                self.logger.warning("Skipping drive without ID")
                return

            drive_name = drive.get("name", "Unnamed Drive")

            # Fetch permissions for this drive
            self.logger.debug(f"Fetching permissions for drive '{drive_name}' ({drive_id})")
            permissions = await self._drive_acl(drive_id)

            self.logger.info(
                f"Fetched {len(permissions)} permissions for drive '{drive_name}'"
            )

            # Convert creation time to epoch milliseconds
            source_created_at = None
            created_time = drive.get("createdTime")
            if created_time:
                try:
                    source_created_at = parse_timestamp(created_time)
                except Exception as e:
                    self.logger.warning(f"Failed to parse creation time for drive {drive_id}: {e}")

            # Create record group
            record_group = RecordGroup(
                name=drive_name,
                org_id=self.data_entities_processor.org_id,
                external_group_id=drive_id,
                description=drive.get("description", "Shared Drive"),
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                group_type=RecordGroupType.DRIVE,
                source_created_at=source_created_at
            )

            # Submit to processor
            await self.data_entities_processor.on_new_record_groups([(record_group, permissions)])
            self.logger.info(f"Successfully synced record group '{drive_name}' ({drive_id})")

        except Exception as e:
            self.logger.error(
                f"Error creating record group for drive '{drive.get('name', 'unknown')}' ({drive.get('id', 'unknown')}): {e}",
                exc_info=True
            )
            raise

    async def _list_shared_drives(self) -> list[dict]:
        """Every shared drive of this domain, before the DRIVE_IDS filter. Kept as the drives listed."""
        self.logger.info("Fetching all shared drives from Google Drive...")
        all_drives: list[dict] = []
        page_token: str | None = None

        while True:
            try:
                # Fetch shared drives with pagination
                result = await self.drive_data_source.drives_list(
                    pageSize=100,  # Maximum allowed by Google Drive API
                    pageToken=page_token,
                    useDomainAdminAccess=True,
                    # Without a field mask the restrictions that narrow every grant in the drive are left out.
                    fields="nextPageToken,drives(id,name,createdTime,restrictions)",
                )

                drives_data = result.get("drives", [])

                all_drives.extend(drives_data)

                # Check for next page
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

                self.logger.info(f"Fetched {len(drives_data)} shared drives (total so far: {len(all_drives)})")

            except Exception as e:
                self.logger.error(f"Error fetching shared drives page: {e}", exc_info=True)
                raise

        self.logger.info(f"Fetched {len(all_drives)} total shared drives")
        self._listed_shared_drive_ids = {d["id"] for d in all_drives if d.get("id")}
        self._shared_drives_listed = True
        return all_drives

    async def _load_listed_shared_drives(self) -> None:
        """The domain's shared drives, when this process has not listed them (a reindex on a fresh instance). Not
        listed, every shared drive reads as another organization's, and its items lose their audience grants and
        restrictions. A failed listing fails the item, which keeps its stored grants and is retried."""
        if self._shared_drives_listed:
            return
        try:
            await self._list_shared_drives()
        except Exception as e:
            raise _ItemReadFailed(f"The shared drives could not be listed: {e}") from e

    async def _sync_record_groups(self) -> List[Dict]:
        """Sync record groups (drives) for all users.

        Returns:
            List of shared drive dictionaries
        """
        try:
            if not self.drive_data_source:
                self.logger.error("Drive data source not initialized. Call init() first.")
                raise ValueError("Drive data source not initialized")

            # Step 1: Sync shared drives
            all_drives = await self._list_shared_drives()

            all_drives = [d for d in all_drives if self._pass_drive_ids_filter(d.get("id", ""))]
            self.logger.info(f"Processing {len(all_drives)} shared drives after DRIVE_IDS filter")

            # Process each shared drive
            for drive in all_drives:
                try:
                    await self._reconcile_drive_restrictions(drive)
                    await self._create_and_sync_shared_drive_record_group(drive)
                except Exception as e:
                    self._sync_ledger.note_incomplete()
                    self.logger.error(
                        f"Failed to sync shared drive '{drive.get('name', 'unknown')}': {e}",
                        exc_info=True
                    )
                    continue

            await self._remove_deleted_shared_drives([d["id"] for d in all_drives if d.get("id")])

            # Step 2: Create "My Drive" record groups for each user
            self.logger.info("Creating 'My Drive' record groups for users...")
            for user in self.synced_users:
                if not user.is_active:
                    continue
                try:
                    await self._create_personal_record_group(user)
                except Exception as e:
                    self._sync_ledger.note_incomplete()
                    if self._run_report is not None and self._run_report.note_user_failure(e, user.email):
                        continue
                    self.logger.error(
                        f"Failed to create 'My Drive' record group for user {user.email}: {e}",
                        exc_info=True
                    )
                    continue

            self.logger.info(
                f"✅ Successfully synced {len(all_drives)} shared drives and {len(self.synced_users)} user drives"
            )

            return all_drives

        except Exception as e:
            self.logger.error(f"❌ Error syncing record groups: {e}", exc_info=True)
            raise

    async def _remove_deleted_shared_drives(self, synced_drive_ids: list[str]) -> None:
        """Remove the shared drives an earlier run synced that Workspace no longer has.

        A deleted shared drive reaches no change feed: its items are never reported
        removed, so without this its record group and records stay searchable. A
        drive missing from the admin ``drives.list`` is removed only once
        ``drives.get`` confirms it is gone, so a short or empty listing cannot wipe
        drives that still exist. Drives still listed but now outside the drive filter
        are not touched here; the filter cleanup owns those. A drive whose removal
        fails or cannot be confirmed is kept and retried.
        """
        stored = await self.drive_delta_sync_point.read_sync_point(SYNCED_SHARED_DRIVES_SYNC_POINT_KEY)
        raw_ids = stored.get("driveIds") if isinstance(stored, dict) else None
        known = set(raw_ids) if isinstance(raw_ids, list) else set()

        not_removed: list[str] = []
        for drive_id in sorted(known - self._listed_shared_drive_ids):
            if not await self._shared_drive_is_gone(drive_id):
                not_removed.append(drive_id)
                continue
            self.logger.info(f"Shared drive {drive_id} is no longer in Workspace; removing its records")
            if not await delete_shared_drive_records(
                self.data_entities_processor, self.connector_id, drive_id, self.logger
            ):
                not_removed.append(drive_id)
                continue
            for user in self.synced_users:
                await self.drive_delta_sync_point.delete_sync_point(
                    generate_record_sync_point_key(
                        RecordType.DRIVE.value, "drives", f"{user.source_user_id}_{drive_id}"
                    )
                )

        await self.drive_delta_sync_point.update_sync_point(
            SYNCED_SHARED_DRIVES_SYNC_POINT_KEY,
            # Known drives still listed stay remembered even when the drive filter now
            # excludes them, so their record group is still removed if they are deleted later.
            {"driveIds": sorted(set(synced_drive_ids) | set(not_removed) | (known & self._listed_shared_drive_ids))},
        )

    async def _note_kept_shared_drive(self, drive_id: str) -> None:
        """A shared drive a member lists that the admin listing left out is not written this run, so the full sync's
        unlink would take its members' access unless it is noted kept. Failing that, nothing may be unlinked."""
        if drive_id in self._listed_shared_drive_ids or drive_id in self._kept_drives_noted:
            return
        self._kept_drives_noted.add(drive_id)
        try:
            await self.data_entities_processor.note_kept_record_group(self.connector_id, drive_id)
        except Exception as e:
            self._sync_ledger.note_incomplete()
            self.logger.warning(f"Shared drive {drive_id} is kept but could not be noted kept: {e}")

    async def _shared_drive_is_gone(self, drive_id: str) -> bool:
        return await self._shared_drive_exists(drive_id) is False

    async def _shared_drive_exists(self, drive_id: str) -> bool | None:
        """Whether a shared drive missing from the listing still exists, by drives.get as the admin: False only on
        404, None when that could not be told."""
        try:
            drive = await self.drive_data_source.drives_get(driveId=drive_id, useDomainAdminAccess=True)
        except Exception as e:
            if isinstance(e, HttpError) and e.resp.status == HttpStatusCode.NOT_FOUND.value:
                return False
            self.logger.warning(f"Could not confirm shared drive {drive_id} was deleted; keeping it: {e}")
            return None
        name = drive.get("name") if isinstance(drive, dict) else None
        self._admin_drive_names[drive_id] = name if isinstance(name, str) else ""
        self.logger.warning(f"Shared drive {drive_id} is missing from the listing but still exists; keeping it")
        return True

    async def _domain_lists_drive(self, drive_id: str, name: str) -> bool | None:
        """Whether the domain's own listing, narrowed to the drive's name, holds it; None when either could not be
        read."""
        if not name:
            return None
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        page_token: str | None = None
        try:
            while True:
                result = await self.drive_data_source.drives_list(
                    pageSize=100, pageToken=page_token, q=f"name = '{escaped}'", useDomainAdminAccess=True,
                    fields="nextPageToken,drives(id)",
                )
                if any(d.get("id") == drive_id for d in result.get("drives") or []):
                    return True
                if not (page_token := result.get("nextPageToken")):
                    return False
        except Exception as e:
            self.logger.warning(f"Could not tell whether shared drive {drive_id} is this domain's: {e}")
            return None

    async def _create_personal_record_group(self, user: AppUser) -> None:
        """Create a personal record group for the user's My Drive."""
        try:
            # Create user-specific GoogleClient with impersonation
            user_drive_client = await GoogleClient.build_from_services(
                service_name="drive",
                logger=self.logger,
                config_service=self.config_service,
                is_individual=False,  # Enterprise connector
                version="v3",
                user_email=user.email,  # Impersonate this user
                connector_instance_id=self.connector_id
            )

            # Create user-specific GoogleDriveDataSource from the client
            user_drive_data_source = self._with_metadata(GoogleDriveDataSource(
                user_drive_client.get_client(),
                executor=self._drive_executor,
                resilience=self.resilience,
            ))

            # Fetch root drive info to get the actual drive ID
            drive_info = await user_drive_data_source.files_get(
                fileId="root",
                supportsAllDrives=True,
                fields=DRIVE_WORKSPACE_FILE_GET_FIELDS,
            )
            drive_id = drive_info.get("id")

            if not drive_id:
                raise HTTPException(
                    status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                    detail=f"Failed to get drive ID for user {user.email}"
                )

            # Create a record group for user's personal drive
            my_drive_record_group = RecordGroup(
                name=f"{user.full_name}'s Drive",
                org_id=self.data_entities_processor.org_id,
                external_group_id=drive_id,
                description="My Drive",
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                group_type=RecordGroupType.DRIVE,
                source_created_at=user.source_created_at
            )

            # Create record group for the user's shared with me files
            shared_with_me_record_group = RecordGroup(
                name=f"{user.full_name}'s Shared with Me",
                org_id=self.data_entities_processor.org_id,
                external_group_id=f"0S:{user.email}",
                description="Shared with Me",
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                group_type=RecordGroupType.DRIVE,
                is_internal=True,
            )

            # Create owner permission for the user
            owner_permission = Permission(
                email=user.email,
                type=PermissionType.OWNER,
                entity_type=EntityType.USER
            )

            # Submit to processor
            await self.data_entities_processor.on_new_record_groups(
                [(my_drive_record_group, [owner_permission]), (shared_with_me_record_group, [owner_permission])]
            )
            self.logger.debug(f"Created 'My Drive' and 'Shared with Me' record groups for user {user.email} with drive ID {drive_id}")

        except Exception:
            # The caller decides how to report it: once per run for a setup problem.
            raise

    async def _process_drive_files_batch(
        self,
        files: List[Dict],
        user_id: str,
        user_email: Optional[str],
        drive_id: str,
        is_shared_drive: bool,
        context_name: str,
        batch_records: List,
        batch_count: int,
        total_counter: int,
        drive_data_source: GoogleDriveDataSource | None = None,
        tracked_folder_ids: Optional[set] = None,
        *,
        force_shared_with_me: bool = False
    ) -> Tuple[List, int, int]:
        """
        Process a batch of files from a drive (shared or user drive).

        Args:
            files: List of file metadata dictionaries
            user_id: The user's account ID (empty string for shared drives)
            user_email: The user's email (None for shared drives)
            drive_id: ID to use as drive ID (drive_id for shared drives, user email for user drives)
            is_shared_drive: Whether this is a shared drive
            context_name: Name for logging context (drive name or user email)
            batch_records: Current batch of records to process
            batch_count: Current batch count
            total_counter: Total counter for tracking processed items
            tracked_folder_ids: Folder scope for this run, or None to sync everything
            force_shared_with_me: Forwarded to `_process_drive_item`; set by the
                shared-with-me paths.

        Returns:
            Tuple of (batch_records, batch_count, total_counter)
        """
        async for record, perms, update in self._process_drive_items_generator(
            files,
            user_id=user_id,
            user_email=user_email,
            drive_id=drive_id,
            is_shared_drive=is_shared_drive,
            drive_data_source=drive_data_source,
            tracked_folder_ids=tracked_folder_ids,
            force_shared_with_me=force_shared_with_me
        ):
            if update.is_deleted:
                await self._handle_record_updates(update)
                continue
            elif update.is_updated:
                self.logger.info(f"📝 Record updated: {record.record_name}")
                await self._handle_record_updates(update)
                continue
            else:
                if (w := _withdrawals.get()) is not None:  # read again after it was withdrawn: as read now
                    for noted in (w.deleted, w.lost, w.unsettled):
                        noted.discard(record.external_record_id)
                batch_records.append((record, perms))
                batch_count += 1
                total_counter += 1

                # Process in batches
                if batch_count >= self.batch_size:
                    self.logger.info(
                        f"💾 Processing batch of {len(batch_records)} records from {context_name}"
                    )
                    await self._flush_batch(batch_records)
                    batch_records = []
                    batch_count = 0
                    await asyncio.sleep(0.1)

        return batch_records, batch_count, total_counter

    async def _flush_batch(self, batch_records: list) -> None:
        """Write a batch of new records, settled against what this sync withdrew since each joined it
        (`_SyncWithdrawals`). A record not written is read again by id on a later run, so nothing is passed over."""
        w = _withdrawals.get()
        if w is None or not (w.deleted or w.lost or w.unsettled):
            if batch_records:
                await self.data_entities_processor.on_new_records(batch_records)
            return
        parents = {record.external_record_id: record.parent_external_record_id for record, _ in batch_records}
        stored: dict[str, Record | None] = {}
        failed = _failed_items.get()
        kept = []
        for record, perms in batch_records:
            verdict = await self._withdrawal_verdict(record, parents, w, stored)
            if verdict == "unknown":
                # Its own removal, or a folder above it, settled nothing (nothing stored, or a folder this sync deleted
                # may hold it): kept, minus this user, only if someone else still opens it. Drive reports a folder's
                # removal alone, and a read by id of an item this user cannot open finds nothing, so a record left
                # out here when someone else opens it would never be written. Undecided is kept too: a record left out
                # on a guess is lost for good, one kept is settled by later reads.
                opened = await self._another_can_open_unstored(record, perms, w.user_email)
                verdict = "deleted" if opened is False else "lost"
            if verdict in ("deleted", "unknown"):
                if failed is not None:
                    failed.add(record.external_record_id)
                continue
            if verdict == "lost":
                record.shared_with_me_record_group_ids = [
                    g for g in record.shared_with_me_record_group_ids or [] if g != f"0S:{w.user_email}"
                ]
                if record.external_record_id not in w.lost and failed is not None:
                    failed.add(record.external_record_id)  # below what they lost: a grant of its own comes back
                kept.append((record, [
                    p for p in perms
                    if not (p.entity_type == EntityType.USER and (p.email or "").lower() == w.user_email)
                ]))
                continue
            kept.append((record, perms))
        if kept:
            await self.data_entities_processor.on_new_records(kept)

    async def _another_can_open_unstored(self, record: Record, perms: list, reporter: str) -> bool | None:
        """Whether someone other than the reporter can still open the file of a new record the sync's own removal
        found nothing stored for, decided share by share from Drive's answers:
        - a user share: that user is asked (files.get);
        - a directory group share: each of its active synced members is asked; a group the directory will not list,
          or with nobody synced to ask, is unknown;
        - an audience share (a discoverable domain or "anyone" share, stored as a group grant): up to AUDIENCE_PROBES
          people of it are asked, those it always holds first, as for a stored record (`_another_synced_user_can_open`);
          a "not found" counts against the share only from those.
        True when any share is still open to someone. False when a read finds the file in the trash (for everyone),
        or when every share answered a definite "cannot open" (not found, a known refusal). Otherwise None: a share
        could not be decided (a failed read, an unlistable group, an audience nobody answered for), which is never
        taken as "nobody can"."""
        by_email = {u.email.lower(): u for u in self.synced_users if u.email and u.is_active}
        synced = await self._synced_user_emails()
        sources: dict[str, GoogleDriveDataSource] = {}
        states: dict[str, str | None] = {}  # email -> "open" / "trashed" / "unable" / None (the read failed)

        async def state_of(email: str) -> str | None:
            if email not in states:
                try:
                    states[email] = await self._file_state_for(record, by_email[email], sources)
                except Exception as e:
                    self.logger.warning(f"Could not ask whether {record.external_record_id} is still open: {e}")
                    states[email] = None
            return states[email]

        verdicts: list[bool | None] = []  # per share: True open, False a definite no, None undecided
        for p in perms:
            if p.entity_type == EntityType.USER and p.email:
                email = p.email.lower()
                if email == reporter:
                    continue
                people = [email] if email in by_email else []
            elif p.entity_type == EntityType.GROUP and (group_id := p.email or p.external_id):
                if _is_audience_group(group_id):
                    # As for a stored record: the people the share always holds first, then those it may reach.
                    # The trash, seen by anyone, is a no for everyone; a "not found" is a no for the share only from
                    # the first.
                    found: list[list[str | None]] = []
                    left = AUDIENCE_PROBES
                    for people in self._audience_people(group_id):
                        pool = [e for e in people if e in synced and e in by_email and e != reporter]
                        asked = secrets.SystemRandom().sample(pool, min(left, len(pool)))
                        left -= len(asked)
                        found.append([await self._audience_member_state(record, by_email[e], sources) for e in asked])
                    if any("trashed" in part for part in found):
                        return False
                    verdicts.append(
                        True if any("open" in part for part in found) else (False if "not_found" in found[0] else None)
                    )
                    continue
                members = await self._synced_group_members(group_id)
                people = sorted(e for e in members or () if e in by_email and e != reporter)
                if members is None:
                    verdicts.append(None)
                    continue
            else:
                continue
            if not people:
                verdicts.append(None)  # nobody synced to ask: someone outside may still open it
                continue
            found = [await state_of(e) for e in people]
            if "trashed" in found:
                return False
            verdicts.append(True if "open" in found else (False if all(f == "unable" for f in found) else None))
        if any(v is True for v in verdicts):
            return True
        if all(v is False for v in verdicts):
            return False
        return None

    async def _withdrawal_verdict(
        self, record: Record, parents: dict[str, str | None], w: _SyncWithdrawals, stored: dict[str, Record | None]
    ) -> str:
        """How a new record stands against what the sync withdrew, through its folders in the batch and the store:
        "deleted" (it, or a folder above it, is gone), "lost" (this user lost it or a folder above it), "unknown" (a
        folder above it is not known, and the sync deleted a folder it may have been in), or "ok". Google does not
        say a trashed or removed folder's descendants each get a change of their own: a change names "the file
        which has changed" (https://developers.google.com/workspace/drive/api/reference/rest/v3/changes), and a
        child is "trashed, either explicitly or from a trashed parent folder"
        (https://developers.google.com/workspace/drive/api/guides/delete)."""
        lost, seen = False, set()
        current: str | None = record.external_record_id
        while current and current not in seen:
            seen.add(current)
            if current in w.deleted:
                return "deleted"
            if current in w.unsettled:
                return "unknown"
            lost = lost or current in w.lost
            if current in w.kept and current != record.external_record_id:
                return "lost" if lost else "ok"  # kept below a folder that went: what is above it does not apply
            if current in parents:
                current = parents[current]
                continue
            if current not in stored:
                stored[current] = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id, external_record_id=current
                )
            if stored[current] is None:
                return "unknown" if w.folder_deleted else ("lost" if lost else "ok")
            current = stored[current].parent_external_record_id
        return "lost" if lost else "ok"

    async def _process_remaining_batch_records(
        self,
        batch_records: List,
        context_name: str
    ) -> Tuple[List, int]:
        """
        Process any remaining records in the batch.

        Args:
            batch_records: Current batch of records to process
            context_name: Name for logging context (drive name or user email)

        Returns:
            Tuple of (empty batch_records, zero batch_count)
        """
        if batch_records:
            self.logger.info(
                f"💾 Processing final batch of {len(batch_records)} records from {context_name}"
            )
            await self._flush_batch(batch_records)

        return [], 0

    async def _handle_drive_error(
        self,
        error: Exception,
        drive_name: str,
        drive_id: str,
        error_type: str = "files"
    ) -> bool:
        """
        Handle errors when syncing a shared drive.

        Args:
            error: The exception that occurred
            drive_name: Name of the shared drive
            drive_id: ID of the shared drive
            error_type: Type of error ("files" or "changes")

        Returns:
            True if should continue to next drive, False if should break
        """
        if isinstance(error, HttpError):
            # Check if it's a 403 error due to insufficient drive membership
            if error.resp.status == HttpStatusCode.FORBIDDEN.value:
                error_reason = None
                try:
                    error_details = error.error_details if hasattr(error, 'error_details') else []
                    if error_details and isinstance(error_details, list):
                        for detail in error_details:
                            if isinstance(detail, dict) and detail.get("reason") == "teamDriveMembershipRequired":
                                error_reason = "teamDriveMembershipRequired"
                                break
                except Exception:
                    pass

                if error_reason == "teamDriveMembershipRequired":
                    self.logger.warning(
                        f"Service account does not have access to shared drive '{drive_name}' (ID: {drive_id}). "
                        f"Skipping this drive. The service account needs to be added as a member of the shared drive."
                    )
                    return True  # Break and continue to next drive

            # For other HttpErrors, log and break
            self.logger.error(
                f"Error fetching {error_type} page from drive '{drive_name}': {error}",
                exc_info=True
            )
            return True  # Break and continue to next drive
        else:
            # For other exceptions, log and break
            self.logger.error(
                f"Error fetching {error_type} page from drive '{drive_name}': {error}",
                exc_info=True
            )
            return True  # Break and continue to next drive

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

    async def _apply_folder_scope_to_change(
        self,
        file_metadata: dict,
        tracked_folder_ids: Optional[set],
        changes_ids: set,
        drive_data_source: GoogleDriveDataSource,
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

        if not pass_folder_filter(file_metadata, tracked_folder_ids):
            # A user the item is only shared with sees no parent, which says nothing about
            # where it lives; a real move out shows its new parent in the owner's feed.
            if file_metadata.get("parents"):
                await self._delete_on_scope_exit(file_id, file_name, tracked_folder_ids)
            return []

        items = [file_metadata]

        is_folder = file_metadata.get("mimeType") == MimeTypes.GOOGLE_DRIVE_FOLDER.value
        if (
            tracked_folder_ids
            and is_folder
            and file_id not in self._folder_seed_ids
            and await has_entered_scope(
                self.data_entities_processor, self.connector_id, file_id, tracked_folder_ids
            )
        ):
            self.logger.info(
                f"📁 Folder {file_name} entered folder-filter scope; fetching descendants"
            )
            async for child_batch in fetch_folder_children(
                file_id,
                changes_ids,
                static_data_source_provider(drive_data_source),
                fields=DRIVE_WORKSPACE_SYNC_FILES_LIST_FIELDS,
            ):
                items.extend(child_batch)

        return items

    async def _my_drive_subtree_to_refresh(
        self,
        file_metadata: dict,
        user: AppUser,
        changes_ids: set,
        drive_data_source: GoogleDriveDataSource,
        tracked_folder_ids: set | None,
    ) -> list[dict]:
        """The items under a changed My Drive folder whose stored grants may now be stale.

        A My Drive item stores the grants Drive lists for it, its folders' grants included, so sharing a
        folder, unsharing it or moving it changes the access of everything under it. Whether Drive reports
        each of those items as changed is not documented; reading the subtree again is the only way to be
        sure. Not done for a rename, which changes nobody's access, nor for a folder first seen now. The
        owner's view is read once per run; anyone else's covers only what they can see, so it is read too.
        """
        folder_id = file_metadata.get("id")
        if not folder_id or file_metadata.get("mimeType") != MimeTypes.GOOGLE_DRIVE_FOLDER.value:
            return []
        existing = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=folder_id
        )
        if existing is None or existing.record_name != file_metadata.get("name"):
            return []
        owned = any(
            (o.get("emailAddress") or "").lower() == user.email.lower() for o in file_metadata.get("owners") or []
        )
        if owned:
            if folder_id in self._refreshed_folders:
                return []
            self._refreshed_folders.add(folder_id)
        items: list[dict] = []
        async for batch in fetch_folder_children(
            folder_id,
            set(changes_ids),
            static_data_source_provider(drive_data_source),
            fields=DRIVE_WORKSPACE_SYNC_FILES_LIST_FIELDS,
            drive_scoped=False,
        ):
            items.extend(
                item for item in batch
                if not item.get("driveId") and pass_folder_filter(item, tracked_folder_ids)
            )
        if items:
            self.logger.info(
                f"📁 Folder {file_metadata.get('name')} changed; re-reading the {len(items)} item(s) under it"
            )
        return items

    async def _delete_on_scope_exit(
        self, file_id: str, file_name: Optional[str], tracked_folder_ids: Optional[set]
    ) -> None:
        """
        Delete the record left behind by an item that moved out of the tracked folder
        scope. A folder takes its whole subtree with it.

        A scope exit is a source-side move, so it applies to every user; whichever
        user's changes feed reports it first performs the delete and the rest no-op.
        """
        exited_scope, existing_record = await has_exited_scope(
            self.data_entities_processor, self.connector_id, file_id, tracked_folder_ids
        )
        if not exited_scope:
            self.logger.debug(
                f"Item {file_name} outside folder filter and has no tracked record; nothing to do"
            )
            return

        if existing_record.mime_type in FOLDER_MIME_TYPES:
            self.logger.info(
                "📁 Folder %s exited folder-filter scope; deleting folder and descendants",
                existing_record.record_name,
            )
            result = await self.data_entities_processor.on_records_deleted_cascade(
                [existing_record.id], self.connector_id, include_trashed_roots=True
            )
            total_deleted = len((result or {}).get("deleted_records") or [])
            self.logger.info(
                "Deleted folder %s and %d descendant(s)",
                existing_record.record_name,
                max(total_deleted - 1, 0),
            )
        else:
            self.logger.info(
                "File %s exited folder-filter scope; deleting record",
                existing_record.record_name,
            )
            await self.data_entities_processor.on_record_deleted(
                record_id=existing_record.id
            )
        _record_withdrawal(file_id, _Withdrawal.DELETED, folder=existing_record.mime_type in FOLDER_MIME_TYPES)

    async def _handle_removed_change(
        self,
        file_id: str | None,
        user: AppUser | None,
        owner_sources: dict[str, GoogleDriveDataSource],
        drive_id: str | None = None,
    ) -> "_Withdrawal | None":
        """Apply a `removed` change from one user's changes feed (None: an undecided one of a user no longer in the
        directory, decided by everyone else).

        Drive reports `removed` both when a file is deleted and when only this user lost
        access to it. For a My Drive file the owner is asked first: a clean "not found",
        or a file in the trash, deletes the record. Otherwise the record is kept only while
        another synced user can still open the file; a record no synced user can open is
        unreachable in PipesHub, so it is deleted even if its owner (outside the Workspace,
        or not a PipesHub user) still has the file. A shared drive file only ever loses
        this user's access here.
        Any failed read or delete raises, so the user's checkpoint stays put and the
        change is read again next sync; ``_apply_removed_change`` bounds how long an
        unrecognised 403 can do that. When whether others can still open it is not
        known yet, this user's own grant is removed before that.
        """
        if not file_id:
            return None
        record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=file_id
        )
        if record is None:
            return _Withdrawal.NOT_STORED  # a new record waiting in the batch is settled when it is flushed
        try:
            return await self._decide_removed_change(record, user, owner_sources, drive_id)
        except _RemovalUndecided:
            await self._drop_reporters_grant(record, user, owner_sources, drive_id)
            raise

    async def _drop_reporters_grant(
        self,
        record: Record,
        user: AppUser | None,
        sources: dict[str, GoogleDriveDataSource],
        drive_id: str | None,
    ) -> None:
        """The user who reported a file removed can no longer open it, whatever the others can: their own grant goes
        now. A failure raises, so the change is held and the grant is removed when it is read again, also when the
        file itself is kept. A user no longer in the directory lost every direct grant then (`_apply_user_status`).

        A My Drive item stores its folders' grants as its own, and Drive promises a change entry for each item below a
        changed one only in a shared drive ("When permissions change on a shared drive or an item inside a shared
        drive, ... The change log records a separate entry for the modified item and for each affected descendant",
        https://developers.google.com/workspace/drive/api/guides/about-changes#syncing_permissions_and_capabilities).
        So for a My Drive item, and each stored item below a My Drive folder, this user is asked whether they can still
        open it (`_drop_grants_of_people_who_cannot_open`). An item whose check fails is listed with the other parked
        items and asked about again on later runs, for all its holders and groups (`_recheck_parked_holders`), so the
        retry needs neither this user still synced nor still in the groups; the others, and the change, go on."""
        if user is None:
            return
        await self.data_entities_processor.delete_permission_from_record(
            record_id=record.id, user_email=user.email, connector_id=record.connector_id
        )
        if drive_id:
            return
        items, pending, seen = [record], [record.external_record_id], set()
        while pending and record.mime_type in FOLDER_MIME_TYPES:
            parent_id = pending.pop()
            if parent_id in seen:
                continue
            seen.add(parent_id)
            # Trashed ones too: restored, they would come back still granting this user.
            for child in await self.data_entities_processor.get_records_by_parent(
                self.connector_id, parent_id, visibility=RecordVisibility.ALL
            ):
                if child.mime_type in FOLDER_MIME_TYPES:
                    pending.append(child.external_record_id)
                items.append(child)
        for item in items:
            try:
                await self._drop_grants_of_people_who_cannot_open(item, sources, only=user)
            except Exception as e:
                self.logger.warning(
                    f"Could not tell whether a user removed from {record.record_name} can still open "
                    f"{item.record_name} ({_failure_summary(e)}); it is checked again on later runs"
                )
                await self._park_holder_recheck(item.external_record_id, None)

    async def _park_holder_recheck(self, file_id: str, reader_email: str | None) -> None:
        """List an item whose holders' check failed (see `_process_drive_item` and `_drop_reporters_grant`), with the
        reader the check left out, so the retry asks the same people. A failed write raises, so the item or the change
        that found it fails and is read again.

        shortcut: one list for the connector, read and rewritten whole; split it if it ever holds many thousands."""
        items = [str(x) for x in ((await self.drive_delta_sync_point.read_sync_point(HOLDER_RECHECK_SYNC_POINT_KEY) or {}).get("items") or [])]
        entry = f"{file_id}:{(reader_email or '').lower()}"  # Drive ids never contain ":"
        if entry not in items:
            await self.drive_delta_sync_point.update_sync_point(HOLDER_RECHECK_SYNC_POINT_KEY, {"items": sorted([*items, entry])})

    async def _recheck_parked_holders(self) -> None:
        """Ask again about each item `_park_holder_recheck` listed: every holder and group but the reader the first
        try left out (an item below a lost folder leaves out nobody). One that is gone or answered leaves the list; one
        whose check fails again stays. Nothing here holds a checkpoint."""
        items = [str(x) for x in ((await self.drive_delta_sync_point.read_sync_point(HOLDER_RECHECK_SYNC_POINT_KEY) or {}).get("items") or [])]
        left: list[str] = []
        for entry in items:
            file_id, _, reader_email = entry.partition(":")
            try:
                record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id, external_record_id=file_id
                )
                if record is not None:
                    await self._drop_grants_of_people_who_cannot_open(
                        record, self._holder_sources, skip_email=reader_email or None
                    )
            except Exception as e:
                self.logger.warning(f"Still not known who can open item {file_id}: {_failure_summary(e)}")
                left.append(entry)
        if left != items:
            await self.drive_delta_sync_point.update_sync_point(HOLDER_RECHECK_SYNC_POINT_KEY, {"items": left})

    async def _drop_grants_of_people_who_cannot_open(
        self,
        record: Record,
        sources: dict[str, GoogleDriveDataSource],
        *,
        only: AppUser | None = None,
        skip_email: str | None = None,
    ) -> None:
        """Remove the grant of each synced user the graph says can open the record (``only``: that user) who Drive
        says cannot: files.get answers 404 notFound when "the user doesn't have read access to a file, or the file
        doesn't exist" (https://developers.google.com/workspace/drive/api/guides/handle-errors#not-found). A file in
        the trash still opens: "other users can still access the file in the owner's trash until it's permanently
        deleted" (`trashed`, https://developers.google.com/workspace/drive/api/reference/rest/v3/files).

        A group's grant goes when one of its members gets that 404: a group permission grants "members of a specific
        group" (https://developers.google.com/workspace/drive/api/guides/manage-sharing), so a member who cannot open
        the item shows the group no longer grants it. Members who can open it another way keep their own grants. An
        audience grant (a discoverable share) is checked the same way: the people it always holds decide, and those of
        other domains it may reach only show it is still open.
        With ``only`` the groups asked about are that user's, and when that user still opens the item (perhaps through a
        share of their own) up to AUDIENCE_PROBES of the group's other members are asked too; otherwise up to
        AUDIENCE_PROBES members of each group, picked at random. A refusal or other error on a member's check decides
        nothing: a group whose asked members all failed to answer is undecided. Every holder and group is tried; then
        the first failure, or an undecided group, raises, so the item, change or parked item is read again rather than
        taken as kept. A group the directory will not list keeps its grant.

        shortcut: a holder outside this deployment's synced users (an external collaborator) cannot be asked and keeps
        their grant; ask through another source if one appears. A group none of whose asked members is cut off keeps
        its grant; ask more members if that proves too few."""
        synced = await self._synced_user_emails()
        by_email = {u.email.lower(): u for u in self.synced_users if u.email}
        holders = await self.data_entities_processor.get_users_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        failure: Exception | None = None  # the first; every other holder and group is still tried
        for holder in holders:
            email = (holder.email or "").lower()
            if (
                not email
                or email == (skip_email or "").lower()
                or (only is not None and email != only.email.lower())
                or email not in synced
                or email not in by_email
            ):
                continue
            try:
                if not await self._user_can_open(record, by_email[email], sources, trashed_opens=True):
                    self.logger.info(f"Removing a grant on {record.record_name}: its holder can no longer open it")
                    await self.data_entities_processor.delete_permission_from_record(
                        record_id=record.id, user_email=holder.email, connector_id=record.connector_id
                    )
            except Exception as e:
                failure = failure or e
        groups = await self.data_entities_processor.get_groups_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        answers: dict[str, bool | None] = {}
        undecided = False

        async def answer(email: str) -> bool | None:
            if email not in answers:
                answers[email] = await self._audience_member_can_open(
                    record, by_email[email], sources, trashed_opens=True
                )
            return answers[email]

        for group in groups:
            group_id = group.source_user_group_id
            if not group_id:
                continue
            if _is_audience_group(group_id):
                # An audience (a discoverable share): the people it always holds decide, those of other domains it
                # may reach only show it is still open, as for a stored record (`_another_synced_user_can_open`).
                own, more = (set(people) for people in self._audience_people(group_id))
            else:
                # A group the directory will not list cannot be asked about; its grant stays, as for a stored record
                # whose group members cannot be read (`_another_synced_user_can_open`).
                own, more = await self._synced_group_members(group_id) or set(), set()

            def pool_of(people: set[str]) -> list[str]:
                return sorted(e for e in people if e in by_email and e in synced and e != (skip_email or "").lower())

            asked: list[str] = []
            if only is not None:
                if only.email.lower() not in own:
                    continue
                asked.append(only.email.lower())
                # The reporting user still opening it may be through a share of their own: the group's other
                # people answer for the group then.
                if await answer(only.email.lower()) is not True:
                    asked_more: list[list[str]] = []
                else:
                    asked_more = [[e for e in pool_of(own) if e != only.email.lower()], pool_of(more - own)]
            else:
                asked_more = [pool_of(own), pool_of(more - own)]
            for pool in asked_more:
                asked += secrets.SystemRandom().sample(pool, min(max(AUDIENCE_PROBES - len(asked) + (only is not None), 0), len(pool)))
            found = [await answer(e) for e in asked]
            if any(answers[e] is False for e in asked if e in own):
                self.logger.info(f"Removing a group's grant on {record.record_name}: a member can no longer open it")
                try:
                    await self.data_entities_processor.delete_group_permission_from_record(
                        record.id, group_id, record.connector_id
                    )
                except Exception as e:
                    failure = failure or e
            elif found and all(f is None for f in found):
                undecided = True  # nobody asked answered: retried, never taken as kept
        if failure is not None:
            raise failure
        if undecided:
            # The item fails (and is read again by id), or the change or parked item stays listed.
            raise _RemovalUndecided(f"Whether a member of a group granted on {record.record_name} can open it is unknown")

    async def _decide_removed_change(
        self, record: Record, user: AppUser | None, owner_sources: dict[str, GoogleDriveDataSource], drive_id: str | None
    ) -> _Withdrawal | None:
        # A shared drive file's OWNER edges are its organizers, and an organizer who
        # left the drive gets "not found" too, so the owner is never asked for one.
        if drive_id and (
            drive_id not in self._synced_drive_ids or not await self._drive_has_synced_member(drive_id)
        ):
            # sync_shared_drives never walks this drive, so nothing else would notice a
            # delete: the record goes once no other synced user can still open the file.
            if not await self._another_synced_user_can_open(record, user, owner_sources):
                await self._delete_record_tree(record)
                return _Withdrawal.DELETED
        elif (
            not drive_id
            and record.external_record_group_id not in self._listed_shared_drive_ids
            and (
                await self._owner_reports_file_gone(record, owner_sources)
                or not await self._another_synced_user_can_open(record, user, owner_sources)
            )
        ):
            await self._delete_record_tree(record)
            return _Withdrawal.DELETED
        # Deleting only their direct USER edge would leave group- and drive-derived
        # access intact, and stale access is the worse way to be wrong here.
        if user is None:
            return None
        self.logger.info(f"Removing permission from record {record.record_name} for user {user.email}")
        await self._drop_reporters_grant(record, user, owner_sources, drive_id)
        return _Withdrawal.LOST

    async def _apply_removed_change(
        self,
        change: dict,
        user: AppUser,
        owner_sources: dict[str, GoogleDriveDataSource],
        held: FolderFailureRuns,
        sync_point_key: str,
    ) -> Exception | None:
        """Apply a `removed` change, giving up on one an unrecognised 403 keeps failing.

        Returns that 403 while the file has failed fewer than MAX_UNRECOGNISED_403_RUNS
        runs in a row, so the caller holds the checkpoint once the rest of the feed is
        read. At the limit only this user's access is dropped and the checkpoint may
        move on; the record stays for everyone else. An undecided check is bounded the
        same way (`_bounded_removal`). Any other failure raises as before.
        """
        file_id = change.get("fileId")
        # They can no longer open it: this run's read of theirs proves nothing for a list cut to what is known.
        if file_id and user.email:
            self._empty_list_readers.get(file_id, set()).discard(user.email.lower())
        try:
            return await self._bounded_removal(
                file_id, change.get("driveId"), held, sync_point_key, self._undecided_key(user),
                partial(self._handle_removed_change, file_id, user, owner_sources, drive_id=change.get("driveId")),
            )
        except HttpError as e:
            if not file_id or not is_unrecognised_403(e):
                raise
            runs = held.record_failure(file_id)
            await self._save_held_removed_changes(held, sync_point_key)
            if runs < MAX_UNRECOGNISED_403_RUNS:
                self.logger.warning(
                    f"Could not tell whether file {file_id}, which {user.email} can no longer open, "
                    "was deleted: Google Drive refused the check with no reason this connector "
                    "recognises (HTTP 403). The change is read again next run "
                    f"(attempt {runs} of {MAX_UNRECOGNISED_403_RUNS})."
                )
                return e
            self.logger.error(
                f"Removing only {user.email}'s access to file {file_id}: Google Drive has refused "
                f"the check with no reason this connector recognises (HTTP 403) on {MAX_UNRECOGNISED_403_RUNS} "
                "runs in a row. The file stays indexed for anyone else who has access, so "
                f"{user.email}'s other changes can sync. A file still in the trash is removed by a "
                "full sync; one deleted for good stays indexed until another user's sync reports the delete."
            )
            record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=file_id
            )
            if record is not None:
                await self.data_entities_processor.delete_permission_from_record(
                    record_id=record.id, user_email=user.email, connector_id=record.connector_id
                )
            _record_withdrawal(file_id, _Withdrawal.LOST if record is not None else _Withdrawal.NOT_STORED)
            return None

    async def _bounded_removal(
        self,
        file_id: str | None,
        drive_id: str | None,
        held: FolderFailureRuns,
        sync_point_key: str,
        undecided_key: str,
        apply: Callable[[], Awaitable[object]],
    ) -> _RemovalUndecided | None:
        """Apply a removed change whose check may stay undecided (people a cut user listing left out, nobody asked
        answering). Returns that while the file has been undecided fewer than MAX_UNRECOGNISED_403_RUNS runs in a
        row, so the caller holds its checkpoint once the rest of the feed is read; the record and its other grants
        stay. At the limit the file is kept, listed under `undecided_key` to be checked again on later runs, and
        the checkpoint may move on: one file nobody answers for must not hold every later change. The reporting
        user's own grant is already gone. Any other failure raises, so the change is read again."""
        if not file_id:
            await apply()
            return None
        try:
            outcome = await apply()
        except _RemovalUndecided as e:
            _record_withdrawal(file_id, _Withdrawal.LOST)  # the reporter's own grant went before it raised
            runs = held.record_failure(file_id)
            await self._save_held_removed_changes(held, sync_point_key)
            if runs < MAX_UNRECOGNISED_403_RUNS:
                self.logger.warning(
                    f"Not yet known whether anyone else can open file {file_id} ({e}); the change is read again "
                    f"next run (attempt {runs} of {MAX_UNRECOGNISED_403_RUNS})"
                )
                return e
            self.logger.error(
                f"Still not known after {MAX_UNRECOGNISED_403_RUNS} runs whether anyone else can open file {file_id} "
                f"({e}); it is kept and checked again on later runs, and the other changes move on"
            )
            await self._park_undecided_removal(undecided_key, f"{file_id}:{drive_id or ''}")
            return None
        # Recorded from what was done, never before: a removal that kept the item, or found nothing stored, takes
        # nothing from a new record of it waiting in the batch except as that outcome says.
        _record_withdrawal(file_id, {
            _Settled.REMOVED: None,  # deleted: recorded where it was deleted
            _Settled.KEPT: _Withdrawal.KEPT,  # the reporting user still opens it
            # The reporting user could not open it: their grant went, whoever else still opens it or is unknown.
            _Settled.LOST: _Withdrawal.LOST,
            _Settled.UNDECIDED: _Withdrawal.LOST,
            _Settled.NOT_STORED: _Withdrawal.NOT_STORED,
        }.get(outcome, outcome) if isinstance(outcome, (_Settled, _Withdrawal)) else None)
        held.clear(file_id)
        await self._save_held_removed_changes(held, sync_point_key)
        return None

    @staticmethod
    def _undecided_key(user: AppUser, drive_id: str | None = None) -> str:
        return f"{UNDECIDED_REMOVALS_SYNC_POINT_PREFIX}{user.source_user_id}" + (f"_{drive_id}" if drive_id else "")

    @staticmethod
    def _undecided_part_key(undecided_key: str, part: int) -> str:
        return f"{undecided_key}_part{part}" if part else undecided_key

    async def _read_undecided(self, undecided_key: str) -> tuple[int, list[list[str]]]:
        """The part the next run checks again, and every part of an undecided list, the first one included."""
        first = await self.drive_delta_sync_point.read_sync_point(undecided_key) or {}
        parts = []
        for part in range(max(int(first.get(UNDECIDED_PARTS) or 1), 1)):
            doc = first if not part else (
                await self.drive_delta_sync_point.read_sync_point(self._undecided_part_key(undecided_key, part)) or {}
            )
            stored = doc.get(UNDECIDED_REMOVALS)
            parts.append([str(x) for x in stored] if isinstance(stored, list) else [])
        return int(first.get(UNDECIDED_NEXT_PART) or 0) % len(parts), parts

    async def _park_undecided_removal(self, undecided_key: str, entry: str) -> None:
        """Add an entry to an undecided list, in the first part with room or a new one. Nothing is dropped: the key
        is indexed first, and a new part is counted before it is written, so no write that fails part way leaves an
        entry where neither the recheck nor the cleanup finds it. A failure raises."""
        _, parts = await self._read_undecided(undecided_key)
        if any(entry in part for part in parts):
            return
        async with self._undecided_keys_lock:
            index = await self.drive_delta_sync_point.read_sync_point(UNDECIDED_REMOVAL_KEYS_SYNC_POINT_KEY) or {}
            keys = [str(k) for k in index.get("keys") or []]
            if undecided_key not in keys:
                await self.drive_delta_sync_point.update_sync_point(
                    UNDECIDED_REMOVAL_KEYS_SYNC_POINT_KEY, {"keys": sorted([*keys, undecided_key])}
                )
        part = next((n for n, p in enumerate(parts) if len(p) < MAX_UNDECIDED_REMOVALS), len(parts))
        if part == len(parts):
            parts.append([])
            await self.drive_delta_sync_point.update_sync_point(undecided_key, {UNDECIDED_PARTS: len(parts)})
            self.logger.warning(
                f"{sum(map(len, parts))} removed files are undecided on one list; it goes on to part {part}"
            )
        await self.drive_delta_sync_point.update_sync_point(
            self._undecided_part_key(undecided_key, part), {UNDECIDED_REMOVALS: sorted([*parts[part], entry])}
        )

    async def _keep_records_no_listing_may_show(self) -> None:
        """Keep the files no listing may show from a full sync's removals. A file in a shared drive no synced user is
        in, shared with an audience alone, is in no listing while its audience opens it.

        Each file on an undecided list counts as seen, so the stale-record cleanup never deletes one: only its recheck
        settles it. In a full sync the runner started, which then unlinks every record the run did not write, each
        file on an undecided list, and each stored record this run did not see that is granted to an audience group,
        is noted kept, a batch at a time. That is decided here, by paging the stored records, whatever the cleanup
        then does (an incremental run, nothing listed, a failure): the removal check and the cleanup's audience check
        (`_unseen_records_an_audience_may_open`) remove one nobody can open. A failed read marks the run incomplete,
        so neither the cleanup nor the unlink removes anything."""
        reconcile = self._sync_ledger.can_reconcile
        full_sync = self.data_entities_processor.full_sync_running(self.connector_id) is True
        if not (reconcile or full_sync):
            return
        kept = 0
        try:
            index = await self.drive_delta_sync_point.read_sync_point(UNDECIDED_REMOVAL_KEYS_SYNC_POINT_KEY) or {}
            for key in index.get("keys") or []:
                for part in (await self._read_undecided(str(key)))[1]:
                    self._undecided_file_ids.update(entry.partition(":")[0] for entry in part)
            if reconcile:
                for file_id in self._undecided_file_ids:
                    self._sync_ledger.see(file_id)
            if full_sync:
                batch: list[str] = []
                for file_id in sorted(self._undecided_file_ids):
                    record = await self.data_entities_processor.get_record_by_external_id(
                        connector_id=self.connector_id, external_record_id=file_id
                    )
                    if record is not None:
                        batch.append(record.id)
                    if len(batch) >= KEPT_RECORDS_BATCH:
                        self.data_entities_processor.note_kept_records(self.connector_id, batch)
                        kept, batch = kept + len(batch), []
                self.data_entities_processor.note_kept_records(self.connector_id, batch)
                kept += len(batch)
                kept += await self._keep_unseen_audience_records_linked()
            kept += await self._keep_memberless_foreign_drive_records(reconcile=reconcile, full_sync=full_sync)
        except Exception as e:
            self.logger.warning(
                f"The undecided removals could not be read ({type(e).__name__}); nothing unseen is removed or unlinked"
            )
            self._sync_ledger.note_incomplete()
            return
        self.logger.info(
            f"{len(self._undecided_file_ids)} undecided removal(s) kept out of the stale-record cleanup; "
            f"{kept} kept linked through the full sync"
        )

    async def _keep_memberless_foreign_drive_records(self, *, reconcile: bool, full_sync: bool) -> int:
        """Keep the records of each stored foreign drive nobody reaches any more from a full sync's removals.

        Its group's grants are revoked and its records kept (`_note_foreign_drives_reached`), but no listing reads
        it, so the stale-record cleanup and the full-sync unlink would otherwise take them. A drive with members is
        read by their syncs, so a file gone from it is still removed. Returns how many; a failed read raises.
        """
        stored = await self.drive_delta_sync_point.read_sync_point(FOREIGN_SHARED_DRIVES_SYNC_POINT_KEY) or {}
        raw = stored.get("drives") or "{}"
        known = json.loads(raw) if isinstance(raw, str) else {}
        kept = 0
        for drive_id, entry in sorted(known.items()):
            # One the sync filter leaves out is not kept: the filter cleanup removes its records.
            if entry.get("members") or not self._pass_drive_ids_filter(drive_id):
                continue
            group = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, drive_id)
            if group is None or not getattr(group, "id", None):
                continue
            after_key: str | None = None
            while True:
                page = await self.data_entities_processor.get_records_by_status(
                    self.connector_id, None, limit=FOREIGN_DRIVE_PAGE_SIZE, record_group_id=group.id,
                    after_key=after_key, visibility=RecordVisibility.ALL,
                )
                if not isinstance(page, list):
                    raise TypeError(f"the records of shared drive {drive_id} were not readable")
                if reconcile:
                    for record in page:
                        self._sync_ledger.see(record.external_record_id)
                if full_sync:
                    self.data_entities_processor.note_kept_records(self.connector_id, [r.id for r in page])
                kept += len(page)
                if len(page) < FOREIGN_DRIVE_PAGE_SIZE or not getattr(page[-1], "id", None):
                    break
                after_key = page[-1].id
        return kept

    async def _keep_unseen_audience_records_linked(self) -> int:
        """Note kept each stored record this run did not see that is granted to an audience group, paging the stored
        records as the stale-record cleanup does. Returns how many. A failed or unreadable page raises."""
        page_size = drive_full_sync_reconciler.RECONCILE_PAGE_SIZE
        kept, after_key = 0, None
        while True:
            page = await self.data_entities_processor.get_records_by_status(
                self.connector_id, None, limit=page_size, is_placeholder=False, after_key=after_key
            )
            if not isinstance(page, list):
                raise TypeError("the stored record listing was not readable")
            batch: list[str] = []
            for record in page:
                if not record.id or record.external_record_id in self._sync_ledger.seen:
                    continue
                groups = await self.data_entities_processor.get_groups_with_permission_to_node(
                    record.id, CollectionNames.RECORDS.value, raise_on_error=True
                )
                if any(_is_audience_group(g.source_user_group_id) for g in groups):
                    batch.append(record.id)
            self.data_entities_processor.note_kept_records(self.connector_id, batch)
            kept += len(batch)
            if len(page) < page_size or not getattr(page[-1], "id", None):
                return kept
            after_key = page[-1].id

    async def _unseen_records_an_audience_may_open(self, unseen: list[Record]) -> set[str]:
        """The records a complete full sync did not see that may still exist: those granted to an audience group
        whose people are not shown unable to open them. A file in a shared drive no synced user is in, shared with an
        audience alone, is in no listing (My Drive's leaves out shared drive files, and "shared with me" only user and
        group grants), yet its audience opens it. Each is checked as for any removal: someone who can open it, or an
        answer nobody gives, keeps it; a clean "nobody can" lets the cleanup remove it. Any other failure raises."""
        kept: set[str] = set()
        for record in unseen:
            groups = await self.data_entities_processor.get_groups_with_permission_to_node(
                record.id, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if not any(_is_audience_group(g.source_user_group_id) for g in groups):
                continue
            try:
                if not await self._another_synced_user_can_open(record, None, {}):
                    continue
            except _RemovalUndecided:
                if record.external_record_id not in self._undecided_file_ids:
                    # Checked again on every run until a clean answer, whatever later deletes the user lists.
                    drive_id = record.external_record_group_id if record.external_record_group_id in self._synced_drive_ids else ""
                    await self._park_undecided_removal(UNDECIDED_KEPT_KEY, f"{record.external_record_id}:{drive_id}")
            kept.add(record.id)
        return kept

    async def _settle_by_asking(self, file_id: str, user: AppUser | None) -> _Settled:
        """Settle an undecided removal of a file in no shared drive (a shared drive's go through
        `_apply_shared_drive_removal`, which asks its members too) by asking everyone else who may open it
        (`_another_synced_user_can_open`): someone can, it is kept; a clean "nobody can", it is removed. A group
        whose members cannot be read, or nobody answering, decides nothing."""
        record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=file_id
        )
        if record is None:
            return _Settled.REMOVED
        try:
            if await self._another_synced_user_can_open(record, user, {}, unknown_is_undecided=True):
                return _Settled.KEPT
        except _RemovalUndecided as e:
            self.logger.info(f"Whether anyone else can open file {file_id} is still not settled: {e}")
            return _Settled.UNDECIDED
        await self._delete_record_tree(record)
        return _Settled.REMOVED

    async def _recheck_unvisited_undecided_removals(self) -> None:
        """Check again the undecided lists no user's run reached: their user left the shared drive, so nobody walks
        it for them, is no longer synced, or is no longer in the directory. Everyone else who may open a file is
        asked, as for any removal, and the user too while they can still sign in. A list's keys are never deleted,
        so one whose user has gone is still checked here every run; until a clean answer, its files stay spared by
        the stale-record cleanup."""
        try:
            index = await self.drive_delta_sync_point.read_sync_point(UNDECIDED_REMOVAL_KEYS_SYNC_POINT_KEY) or {}
            keys = [k for k in map(str, index.get("keys") or []) if k not in self._undecided_visited]
            active = await self._synced_user_emails() if keys else set()
        except Exception as e:
            self.logger.warning(f"The undecided removals could not be listed ({type(e).__name__}); checked next run")
            return
        for key in keys:
            reporter = next(
                (u for u in self.synced_users if key == (own := self._undecided_key(u)) or key.startswith(f"{own}_")),
                None,
            )
            # Source user ids hold no "_", so what follows the first one is the shared drive.
            drive_id = key.removeprefix(UNDECIDED_REMOVALS_SYNC_POINT_PREFIX).partition("_")[2] or None
            try:
                source = (
                    await self._build_user_drive_data_source(reporter)
                    if reporter and reporter.email and reporter.email.lower() in active else None
                )

                async def settle(
                    file_id: str, entry_drive_id: str | None, reporter: AppUser | None = reporter,
                    drive_id: str | None = drive_id, source: GoogleDriveDataSource | None = source,
                ) -> _Settled:
                    # A shared drive file, by its list or its entry: its members are asked too.
                    if drive := drive_id or entry_drive_id:
                        return await self._apply_shared_drive_removal(
                            file_id, reporter, drive, source, ask_audience=True
                        )
                    return await self._settle_by_asking(file_id, reporter)

                await self._recheck_undecided_removals(key, reporter, source, settle)
            except Exception as e:
                self.logger.warning(f"An undecided list could not be checked again ({type(e).__name__}); next run")

    async def _recheck_undecided_removals(
        self,
        undecided_key: str,
        user: AppUser | None,
        source: GoogleDriveDataSource | None,
        settle: Callable[[str, str | None], Awaitable[_Settled]],
    ) -> None:
        """At the start of a run, full listing or not, check again the removals kept undecided past the limit, one
        part of the list per run, the parts in turn, until a clean answer settles each: the file is removed or kept
        as for any removed change, the user can open it again (their feed then reports what changed), or its record
        is gone (never by the stale-record cleanup, which spares these). One still undecided, or whose check fails,
        stays listed. Nothing here holds a checkpoint. Without a source the user is not asked (they cannot sign in)."""
        self._undecided_visited.add(undecided_key)
        part, parts = await self._read_undecided(undecided_key)
        part = next((n % len(parts) for n in range(part, part + len(parts)) if parts[n % len(parts)]), part)
        entries = parts[part]
        left: list[str] = []
        for entry in entries:
            file_id, _, drive_id = entry.partition(":")
            try:
                record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id, external_record_id=file_id
                )
                if record is None or (
                    user is not None and source is not None and await self._user_can_open(record, user, {user.email: source})
                ):
                    continue
                if await settle(file_id, drive_id or None) is _Settled.UNDECIDED:
                    left.append(entry)
            except Exception as e:
                self.logger.warning(f"Whether anyone else can open file {file_id} is still not settled: {e}")
                left.append(entry)
        if left != entries:
            await self.drive_delta_sync_point.update_sync_point(
                self._undecided_part_key(undecided_key, part), {UNDECIDED_REMOVALS: left}
            )
        if len(parts) > 1 and entries:
            await self.drive_delta_sync_point.update_sync_point(
                undecided_key, {UNDECIDED_NEXT_PART: (part + 1) % len(parts)}
            )

    async def _apply_shared_drive_removal(
        self,
        file_id: str | None,
        user: AppUser | None,
        drive_id: str,
        user_drive_data_source: GoogleDriveDataSource | None,
        *,
        ask_audience: bool = False,
    ) -> _Settled:
        """Apply a `removed` change from a shared drive's feed.

        Drive reports `removed` when a file is deleted, but also when it moved to another drive or My Drive,
        and when a limited-access folder shut this member out. Deleting on the change alone dropped a moved
        file whenever its new place was synced first, and a restricted one for every other member. So the
        record goes only when no synced user who could have it can open it, or it is in the trash. A read
        that fails another way raises, so the drive's checkpoint stays and the change is read again. Returns what
        was decided: KEPT when someone can open it, UNDECIDED when a member group of the drive could not be read.
        `ask_audience` (checking an undecided removal again) also asks the people of its audience groups, after the
        drive's members and the record's holders: a file in a drive no synced user is in is reached through them.
        """
        if not file_id:
            return _Settled.REMOVED
        record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=file_id
        )
        if record is None:
            return _Settled.NOT_STORED
        unknown = False
        sources = {user.email: user_drive_data_source} if user and user_drive_data_source else {}
        opened_by: dict[str, str] = {}  # who confirmed each kept item is still open

        async def still_open(item: Record) -> bool:
            nonlocal unknown
            for candidate in await self._removal_candidates(item, user, drive_id):
                source = sources.get(candidate.email)
                if source is None:
                    source = await self._build_user_drive_data_source(candidate)
                    sources[candidate.email] = source
                try:
                    metadata = await source.files_get(
                        fileId=item.external_record_id, supportsAllDrives=True, fields="id, trashed, driveId"
                    )
                except HttpError as e:
                    if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                        continue
                    raise
                if metadata.get("trashed"):
                    return False
                self.logger.info(f"Keeping {item.record_name}: {candidate.email} can still open it")
                opened_by[item.external_record_id] = candidate.email.lower()
                return True
            if drive_id in self._drive_members_unread:
                # Unknown is not empty: a member of that group may still open it. Kept, as for a group grant whose
                # members cannot be read, so a refusal that does not clear does not hold the drive's changes.
                self.logger.info(f"Keeping {item.record_name}: a member group of its drive could not be read")
                await self._drop_reporters_grant(item, user, sources, drive_id)
                unknown = True
                return True
            holders = await self.data_entities_processor.get_users_with_permission_to_node(
                item.id, CollectionNames.RECORDS.value, raise_on_error=True
            )
            self._raise_if_cut_listing_left_out(
                item, {*self._drive_member_emails.get(drive_id, ()), *((u.email or "").lower() for u in holders)}, user
            )
            if ask_audience:
                return await self._another_synced_user_can_open(item, user, sources, unknown_is_undecided=True)
            return False

        try:
            if await still_open(record):
                if unknown:
                    return _Settled.UNDECIDED
                if user is not None and opened_by.get(record.external_record_id) != user.email.lower():
                    # The drive's feed reported it removed for this user, and their own check did not open it.
                    await self._drop_reporters_grant(record, user, sources, drive_id)
                    return _Settled.LOST
                return _Settled.KEPT
            if record.mime_type in FOLDER_MIME_TYPES:
                kept = await remove_folder_confirming_contents(
                    self.data_entities_processor, self.connector_id, record, still_open, self.logger
                )
                for kept_id in kept:  # still open elsewhere: what is below them stays
                    _record_withdrawal(kept_id, _Withdrawal.KEPT)
            else:
                await self.data_entities_processor.on_record_deleted(record_id=record.id)
            _record_withdrawal(record.external_record_id, _Withdrawal.DELETED, folder=record.mime_type in FOLDER_MIME_TYPES)
            return _Settled.REMOVED
        except _RemovalUndecided:
            await self._drop_reporters_grant(record, user, sources, drive_id)
            raise

    async def _list_drives_again_once(self) -> None:
        """Once per shared drive, every member lists it from the start. An earlier version gave a reader an item's
        permission list did not name a grant of their own on it, standing in for their drive membership, and that
        grant outlasted a limit or a removal from the drive. Read again, each item gets its exact list, and the
        limited folders found are checked below (_clear_cut_out_grants_below_limited_folders)."""
        marker = await self.drive_delta_sync_point.read_sync_point(STAND_IN_CLEANUP_SYNC_POINT_KEY) or {}
        done = set(marker.get(STAND_IN_CLEANED_DRIVES) or [])
        for drive_id in sorted(self._synced_drive_ids - done):
            await self._read_drive_again(drive_id, reseed=False)
            self._upgrade_drives.add(drive_id)

    async def _clear_cut_out_grants_below_limited_folders(self) -> None:
        """For every folder that turned limited, this run or an earlier one not finished, settle the grants its
        stored descendants hold for members of the drive, who now reach them only if a grant names them: a limit cuts
        the members' access through the drive, and a grant of a member's own could have stood in for it.

        First, at once and for the whole subtree, the members' own grants on the descendants go, in batches on the
        store (Managers', who keep access through limits, stay). Then each descendant's list is read as a member who
        can read sharing, and the members it names directly get their grants back, at most
        LIMITED_SUBTREE_MAX_CHECKS descendants a run: until a descendant is read, a member it names directly cannot
        open it here (a short under-admit, never an over-admit). The rest, and a folder whose step failed, wait on
        the checkpoint for the next run."""
        pending = await self._load_limited_pending()
        left: list[dict[str, object]] = []
        budget = [LIMITED_SUBTREE_MAX_CHECKS]  # spent in place, so a check that raises still counts
        children_by_drive: dict[str, dict[str, list[Record]]] = {}
        for (drive_id, folder_id), state in sorted(pending.items(), key=lambda kv: kv[0]):
            if self._shared_drives_listed and drive_id not in self._listed_shared_drive_ids:
                # A listing can come back short, so only a drive confirmed gone, or one with no record group (another
                # organization's, which an earlier version queued), is dropped. One that still exists is settled.
                group = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, drive_id)
                exists = await self._shared_drive_exists(drive_id) if group is not None else False
                if exists is False:
                    self.logger.info(f"Shared drive {drive_id} is gone or not this Workspace's; folder {folder_id} is dropped")
                    continue
                if exists is None:  # unknown this run: kept, and its members are not read
                    if state.get("stripped"):  # grants to give back are waiting on it
                        self._sync_ledger.note_incomplete()
                    left.append({"drive": drive_id, "folder": folder_id, **state})
                    continue
            try:
                if drive_id not in children_by_drive:
                    children_by_drive[drive_id] = await self._stored_children_of_drive(drive_id)
                done = await self._clear_cut_out_grants_below(
                    drive_id, folder_id, state, budget, children_by_drive[drive_id]
                )
            except Exception as e:
                self.logger.warning(
                    f"The items below limited folder {folder_id} could not be settled ({type(e).__name__}: {e}); "
                    "they are settled next run"
                )
                self._sync_ledger.note_incomplete()
                done = False
            if not done:  # kept with the progress made, whether or not it raised
                left.append({"drive": drive_id, "folder": folder_id, **state})
        if pending:
            async with self._limited_pending_lock:
                await self._save_limited_pending(left)
        if self._upgrade_drives:
            marker = await self.drive_delta_sync_point.read_sync_point(STAND_IN_CLEANUP_SYNC_POINT_KEY) or {}
            done = sorted(set(marker.get(STAND_IN_CLEANED_DRIVES) or []) | self._upgrade_drives)
            await self.drive_delta_sync_point.update_sync_point(STAND_IN_CLEANUP_SYNC_POINT_KEY, {STAND_IN_CLEANED_DRIVES: done})

    async def _load_limited_pending(self) -> dict[tuple[str, str], dict[str, object]]:
        """The folders waiting for their descendants to be settled: whether their members' own grants were taken
        off yet ("stripped"), the last descendant read since ("after"), and the descendants whose read failed, read
        again first ("retry")."""
        stored = await self.drive_delta_sync_point.read_sync_point(LIMITED_SUBTREES_SYNC_POINT_KEY) or {}
        raw = stored.get("pending") or "[]"
        try:
            entries = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            entries = []
        return {
            (entry["drive"], entry["folder"]): {
                "after": entry.get("after"), "stripped": bool(entry.get("stripped")),
                "retry": [str(i) for i in entry.get("retry") or []],
            }
            for entry in entries or [] if isinstance(entry, dict) and entry.get("drive") and entry.get("folder")
        }

    async def _save_limited_pending(self, entries: list[dict[str, object]]) -> None:
        await self.drive_delta_sync_point.update_sync_point(
            LIMITED_SUBTREES_SYNC_POINT_KEY, {"pending": json.dumps(entries, sort_keys=True)}
        )

    async def _queue_limited_subtree(self, drive_id: str, folder_id: str) -> None:
        """Note a folder that turned limited on the checkpoint at once: the user's feed checkpoint can move past
        the change before the run settles the folder's descendants, and nothing would report it again. A folder
        already waiting starts over: it turned limited again."""
        async with self._limited_pending_lock:
            pending = await self._load_limited_pending()
            pending[(drive_id, folder_id)] = {"after": None, "stripped": False, "retry": []}
            await self._save_limited_pending(
                [{"drive": d, "folder": f, **state} for (d, f), state in sorted(pending.items(), key=lambda kv: kv[0])]
            )

    async def _stored_children_of_drive(self, drive_id: str) -> dict[str, list[Record]]:
        """The stored records of a shared drive by their parent's external id. A failed read raises."""
        children: dict[str, list[Record]] = {}
        group = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, drive_id)
        if group is None or not getattr(group, "id", None):
            return children
        page_after: str | None = None
        page_size = drive_full_sync_reconciler.RECONCILE_PAGE_SIZE
        while True:
            page = await self.data_entities_processor.get_records_by_status(
                self.connector_id, None, limit=page_size, record_group_id=group.id, after_key=page_after
            )
            if not isinstance(page, list):
                raise TypeError("the stored record listing was not readable")
            for record in page:
                if record.parent_external_record_id:
                    children.setdefault(record.parent_external_record_id, []).append(record)
            if len(page) < page_size or not getattr(page[-1], "id", None):
                return children
            page_after = page[-1].id

    async def _clear_cut_out_grants_below(
        self, drive_id: str, folder_id: str, state: dict[str, object], budget: list[int],
        children: dict[str, list[Record]],
    ) -> bool:
        """Settle the stored descendants of one limited folder, recording progress in `state` and spending `budget`
        as it goes, so a failure keeps both. Returns whether it is finished. A failed read raises."""
        below: list[Record] = []
        todo, seen = [folder_id], {folder_id}
        while todo:
            for child in children.get(todo.pop(), ()):
                if child.external_record_id not in seen:
                    seen.add(child.external_record_id)
                    below.append(child)
                    todo.append(child.external_record_id)
        members = set(await self._drive_member_email_list(drive_id))
        managers = set(await self._drive_manager_emails(drive_id))
        if drive_id in self._drive_members_unread or drive_id in self._drive_sharers_unread:
            # Unknown, not empty: anyone could be a member or a Manager through the group, so nothing is decided.
            raise RuntimeError(f"A member group of shared drive {drive_id} could not be listed")
        cut = members - managers
        below.sort(key=lambda r: r.id)
        if not state.get("stripped"):
            await self.data_entities_processor.remove_user_grants_from_records(
                [r.id for r in below if r.id], cut, self.connector_id
            )
            state.update(after=None, stripped=True, retry=[])
        read_as = {"inherited_permissions_disabled": False, "inherits_from_drive": True, "item_drive_id": drive_id}

        async def give_back(record: Record) -> bool:
            """Give back the direct grants the descendant's list names. False when its read failed: it waits in
            the retry list, and the descendants after it are still read.

            shortcut: with no Manager to list it, nothing is given back, so a member's own share below the folder
            (a writer's too) is lost; asking each member as themselves cannot tell their own share from a group's or
            the folder's, and a user grant written from that would outlast those. An active Manager avoids it."""
            try:
                # Raises when someone who can read sharing got no list: nothing is decided from it.
                managed = await self._permissions_as_drive_manager(record.external_record_id, drive_id, None, read_as)
                # No one can read it: a member reaches it through the drive only (decision for such drives).
                named = [
                    p for p in (managed[0] if managed is not None else ())
                    if p.entity_type == EntityType.USER and (p.email or "").lower() in cut
                ]
                if named:
                    await self.data_entities_processor.add_permission_to_record(record, named)
                    _note_grants(named)
            except Exception as e:
                self.logger.warning(
                    f"The grants of {record.external_record_id} below limited folder {folder_id} could not be given "
                    f"back yet ({type(e).__name__}: {e}); it is read again next run"
                )
                self._sync_ledger.note_incomplete()
                return False
            return True

        by_id = {r.id: r for r in below}
        retry = [i for i in state.get("retry") or [] if i in by_id]  # one no longer stored is not read
        state["retry"] = retry
        for record_id in list(retry):
            if budget[0] <= 0:
                return False
            budget[0] -= 1
            if await give_back(by_id[record_id]):
                retry.remove(record_id)
        for record in below:
            after = state.get("after")
            if after is not None and record.id <= after:
                continue
            if budget[0] <= 0:
                return False
            budget[0] -= 1
            if not await give_back(record):
                retry.append(record.id)
            state["after"] = record.id
        return not retry

    async def _is_drive_member(self, drive_id: str, email: str) -> bool:
        """Whether the person is a member of the shared drive. Raises when they are not on its member list but a
        member group could not be listed: they may be a member through it, and either answer could give or withhold
        access wrongly, so the item fails, keeps what is stored, and is read again."""
        if email.lower() in await self._drive_member_email_list(drive_id):
            return True
        if drive_id in self._drive_members_unread:
            raise RuntimeError(f"A member group of shared drive {drive_id} could not be listed")
        return False

    async def _drive_member_email_list(self, drive_id: str) -> list[str]:
        """Everyone who is a member of a shared drive, directly or through a member group, synced or not, this run.
        A member group the directory cannot list adds nobody, and marks the drive's members unread."""
        if drive_id not in self._drive_member_emails:
            members: list[str] = []
            for permission in await self._drive_acl(drive_id):
                if permission.entity_type == EntityType.USER and permission.email:
                    members.append(permission.email.lower())
                elif permission.entity_type == EntityType.GROUP and permission.external_id:
                    people = await self._group_member_emails(permission.external_id)
                    if people is None:
                        self._drive_members_unread.add(drive_id)
                    members.extend(sorted(people or ()))
            self._drive_member_emails[drive_id] = members
        return self._drive_member_emails[drive_id]

    async def _drive_role_of(self, drive_id: str, email: str) -> str | None:
        """The highest role (a PermissionType value) a shared drive's member list gives a person, directly or through
        a member group; None when it names them nowhere. A member group the directory cannot list adds nothing."""
        email, best = email.lower(), None
        for permission in await self._drive_acl(drive_id):
            if permission.entity_type == EntityType.USER:
                named = (permission.email or "").lower() == email
            elif permission.entity_type == EntityType.GROUP and permission.external_id:
                named = email in (await self._group_member_emails(permission.external_id) or ())
            else:
                named = False
            if named and PERMISSION_HIERARCHY.get(permission.type.value, 0) > PERMISSION_HIERARCHY.get(best or "", 0):
                best = permission.type.value
        return best

    async def _drive_acl(self, drive_id: str) -> list[Permission]:
        """A shared drive's member list, read once a run (as the admin) for every use of it."""
        if drive_id not in self._drive_acls:
            self._drive_acls[drive_id] = (await self._fetch_permissions(drive_id, is_drive=True))[0]
        return self._drive_acls[drive_id]

    async def _drive_members_by_role(self, drive_id: str) -> tuple[list[str], list[str]]:
        """Active Workspace users who are a shared drive's Managers, and those who are its Content managers or
        Contributors, directly or through a member group, this run. Not only those this deployment syncs: reading an
        item's sharing as one syncs nothing of theirs. A member group the directory cannot list adds nobody."""
        if drive_id not in self._drive_managers:
            by_type: dict[PermissionType, list[str]] = {PermissionType.OWNER: [], PermissionType.WRITE: []}
            for permission in await self._drive_acl(drive_id):
                if permission.type not in by_type:
                    continue
                if permission.entity_type == EntityType.USER and permission.email:
                    by_type[permission.type].append(permission.email.lower())
                elif permission.entity_type == EntityType.GROUP and permission.external_id:
                    people = await self._group_member_emails(permission.external_id)
                    if people is None:  # unknown, not empty: who can read sharing is not known
                        self._drive_sharers_unread.add(drive_id)
                    by_type[permission.type].extend(sorted(people or ()))
            active = {u.email.lower() for u in self.synced_users if u.email and u.is_active}
            managers = [e for e in dict.fromkeys(by_type[PermissionType.OWNER]) if e in active]
            writers = [e for e in dict.fromkeys(by_type[PermissionType.WRITE]) if e in active and e not in managers]
            self._drive_managers[drive_id] = (managers, writers)
            if not managers and not writers:
                self.logger.warning(
                    f"Shared drive {drive_id} has no active member who can read its items' sharing, so its members "
                    "reach them through the drive only. Adding an active Manager to the drive restores exact sharing"
                )
        return self._drive_managers[drive_id]

    async def _drive_manager_emails(self, drive_id: str) -> list[str]:
        """Active Workspace users who are Managers of a shared drive; they keep access through limited folders."""
        return (await self._drive_members_by_role(drive_id))[0]

    async def _drive_sharing_readers(self, drive_id: str) -> list[str]:
        """Who can read a shared drive item's sharing, Managers first: "Can access detailed file permissions" is Yes
        for Managers, Content managers and Contributors, No for Commenters and Viewers
        (https://developers.google.com/workspace/drive/api/guides/ref-roles). Only Managers keep access through a
        limited folder (https://developers.google.com/workspace/drive/api/guides/limited-expansive-access), so a
        Content manager or Contributor a limit cuts out is passed over when their read is refused."""
        managers, writers = await self._drive_members_by_role(drive_id)
        return [*managers, *writers]

    async def _permissions_as_drive_manager(
        self, file_id: str, drive_id: str, user_email: str | None, read_as: dict
    ) -> tuple[list[Permission], bool, list[str]] | None:
        """The item's permission list read as a member of its shared drive who can read sharing (Managers first,
        then Content managers and Contributors), for a reader who cannot. None when none could read it: the
        reader's own grant is all that is known then.

        `user_email` stays the reader, so a link share still grants the reader as their own full read would. The
        list is the same for every member of the drive, so it is read once per item and run for all of them, the
        members' syncs that run side by side included."""
        member = (user_email or "").lower() in await self._drive_member_email_list(drive_id)
        key = (file_id, None if member else (user_email or "").lower())
        async with self._manager_read_locks.setdefault(key, asyncio.Lock()):
            if key not in self._manager_reads:
                self._manager_reads[key] = await self._read_as_drive_manager(file_id, drive_id, user_email, read_as)
        read = self._manager_reads[key]
        if read is None:
            return None
        permissions, is_fallback, shared = read
        return DrivePermissionBatch(
            list(permissions),
            saw_permission_details=getattr(permissions, "saw_permission_details", False),
            user_grants=getattr(permissions, "user_grants", None),
            grant_details_seen=getattr(permissions, "grant_details_seen", False),
            allowed_email=getattr(permissions, "allowed_email", None),
        ), is_fallback, list(shared)

    async def _read_as_drive_manager(
        self, file_id: str, drive_id: str, user_email: str | None, read_as: dict
    ) -> tuple[list[Permission], bool, list[str]] | None:
        by_email = {u.email.lower(): u for u in self.synced_users if u.email and u.is_active}
        tried, unanswered = 0, False
        for email in await self._drive_sharing_readers(drive_id):
            if email == (user_email or "").lower() or email not in by_email:
                continue
            if tried >= MAX_IMPERSONATION_CANDIDATES:
                break
            tried += 1
            source = self._manager_sources.get(email)
            if source is None:
                source = self._manager_sources[email] = await self._build_user_drive_data_source(by_email[email])
            try:
                # can_share: an empty list from one who can read sharing is not an answer; the next is asked.
                read = await self._fetch_permissions(
                    file_id, is_drive=False, user_email=user_email, drive_data_source=source, can_share=True, **read_as
                )
            except _EmptyPermissionList:
                unanswered = True
                continue
            except HttpError as e:
                if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                    continue
                raise
            if not read[1]:
                return read
        if unanswered:
            # One who can read sharing got no entries, which is not a list: nothing is decided from it.
            raise _EmptyPermissionList(f"No one who can read the sharing of {file_id} got a list")
        if drive_id in self._drive_sharers_unread:
            raise RuntimeError(f"Who can read the sharing of shared drive {drive_id} is unknown: a group was not listed")
        return None

    async def _removal_candidates(self, record: Record, user: AppUser | None, drive_id: str) -> list[AppUser]:
        """Synced users who could still open a file a drive feed reported removed: the reporting user, the
        drive's synced members, and those the record grants access to. At most MAX_IMPERSONATION_CANDIDATES."""
        synced = await self._synced_user_emails()
        wanted: list[str] = [user.email.lower()] if user else []
        if drive_id in self._synced_drive_ids:
            wanted.extend(await self._drive_member_email_list(drive_id))
        holders = await self.data_entities_processor.get_users_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        wanted.extend((u.email or "").lower() for u in holders)
        by_email = {u.email.lower(): u for u in self.synced_users if u.email}
        out: list[AppUser] = []
        for email in dict.fromkeys(wanted):
            if email in synced and email in by_email:
                out.append(by_email[email])
            if len(out) >= MAX_IMPERSONATION_CANDIDATES:
                break
        # A reporter who can no longer sign in (an undecided list checked again without its user's run) cannot answer.
        if user is not None and user not in out and user.email.lower() in synced:
            out.insert(0, user)
        return out

    async def _save_held_removed_changes(self, held: FolderFailureRuns, sync_point_key: str) -> None:
        # Saved as soon as it changes, so a run that fails on something else still counts.
        if held.changed:
            await self.drive_delta_sync_point.update_sync_point(
                sync_point_key, {HELD_REMOVED_CHANGES: held.to_stored()}
            )
            held.saved()

    async def _drive_has_synced_member(self, drive_id: str) -> bool:
        """Whether an active synced user belongs to a shared drive, directly or through a group.

        Only then does sync_shared_drives walk the drive and remove a file really
        deleted from it. Read once per run; a failed read raises.
        """
        if drive_id in self._drive_has_member_cache:
            return self._drive_has_member_cache[drive_id]
        synced = await self._synced_user_emails()
        permissions = await self._drive_acl(drive_id)
        found = False
        for permission in permissions:
            if permission.entity_type == EntityType.USER:
                found = (permission.email or "").lower() in synced
            elif permission.entity_type == EntityType.GROUP and permission.external_id:
                # A group grant keeps the group's email in external_id.
                members = await self._synced_group_members(permission.external_id)
                # A group the directory won't list may hold a synced user; don't read it as empty.
                found = members is None or bool(members)
            if found:
                break
        self._drive_has_member_cache[drive_id] = found
        return found

    async def _synced_group_members(self, group_email: str) -> set[str] | None:
        """Emails of the synced users in a group, nested groups included.

        None when the directory doesn't know the group or says "forbidden", so the
        caller can tell "nobody synced is in it" from "can't say". Read once per run;
        any other failed read raises, so the change is read again next sync.
        """
        if group_email in self._group_members_cache:
            return self._group_members_cache[group_email]
        try:
            members = await self._fetch_group_members(group_email, include_derived=True)
        except HttpError as e:
            # A 403 with no reason, or one not known here, may clear, so it is not a refusal.
            if e.resp.status != HttpStatusCode.NOT_FOUND.value and not is_directory_refusal_403(e):
                raise
            self.logger.info(f"The directory could not list the members of {group_email}: {e}")
            found = None
            self._group_people[group_email] = None
        else:
            if any(str(m.get("type", "")).upper() == "CUSTOMER" for m in members):
                # "CUSTOMER: The member represents all users in a domain", with no email returned
                # (https://developers.google.com/workspace/admin/directory/reference/rest/v1/members): who it holds is
                # not listed here, so the group is unknown, as one the directory refuses to list.
                self.logger.info(f"Group {group_email} holds every user of a domain; its people are not listed")
                found = None
                self._group_people[group_email] = None
            else:
                synced = await self._synced_user_emails()
                found = {email for m in members if (email := (m.get("email") or "").lower()) in synced}
                self._group_people[group_email] = {
                    email for m in members
                    if str(m.get("type", "USER")).upper() != "GROUP" and (email := (m.get("email") or "").lower())
                }
        self._group_members_cache[group_email] = found
        return found

    async def _group_member_emails(self, group_email: str) -> set[str] | None:
        """Everyone the directory lists in a group, nested groups included and synced or not (an outsider is
        a member too); None when the directory cannot list it."""
        await self._synced_group_members(group_email)
        return self._group_people[group_email]

    async def _synced_user_emails(self) -> set[str]:
        """Emails of the active users this deployment syncs, the only ones whose syncs walk drives."""
        if self._deployment_emails is None:
            users = await self._get_users_to_sync(self.synced_users)
            self._deployment_emails = {u.email.lower() for u in users if u.is_active and u.email}
        return self._deployment_emails

    async def _another_synced_user_can_open(
        self, record: Record, removed_for: AppUser | None, owner_sources: dict[str, GoogleDriveDataSource],
        *, unknown_is_undecided: bool = False,
    ) -> bool:
        """Whether a synced user other than ``removed_for`` (None: a user no longer in the directory) can still open
        the record's file.

        Asks each active synced user the graph holds a permission for, directly or
        through a group grant, then up to AUDIENCE_PROBES people of each audience group
        granted on it. "Not found", a known permission refusal, or the trash count as
        unable; for an audience, only "not found" or the trash. A group whose members the
        directory won't list counts as able, so the file is kept; any other failure, and
        an audience none of whose people asked said "not found", raises, so the change is
        read again next sync. So does a cut user listing that left out someone who may
        still open it: an empty pool of people to ask is not "nobody can".
        """
        holders = await self.data_entities_processor.get_users_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        groups = await self.data_entities_processor.get_groups_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        holder_emails = {(u.email or "").lower() for u in holders} & await self._synced_user_emails()
        # Everyone who may open it, listed or not: a cut user listing leaves some of them out of the people asked.
        may_open = {(u.email or "").lower() for u in holders}
        audiences: list[str] = []
        for group in groups:
            if _is_audience_group(group.source_user_group_id):
                audiences.append(group.source_user_group_id)
                continue
            members = await self._synced_group_members(group.source_user_group_id)
            if members is None:
                if unknown_is_undecided:
                    raise _RemovalUndecided(f"The members of a group that can open {record.record_name} are unread")
                self.logger.info(
                    f"Keeping {record.record_name}: the members of {group.source_user_group_id}, "
                    "which can open it, could not be read"
                )
                return True
            holder_emails |= members
            may_open |= self._group_people.get(group.source_user_group_id) or set()

        by_email = {u.email.lower(): u for u in self.synced_users if u.email}
        others = {e: u for e, u in by_email.items() if not removed_for or e != removed_for.email.lower()}
        for email in sorted(holder_emails):
            if email in others and await self._user_can_open(record, others[email], owner_sources):
                return True
        # Everyone in an audience has the same access, so a few of them answer for all: "not found" for one of them
        # says its share is gone. Picked at random, so no fixed few decide every time; never kept only because the
        # audience is large, which would keep its grant for good.
        synced = await self._synced_user_emails()
        unanswered: list[str] = []
        for group_id in dict.fromkeys(audiences):
            # The people it always holds first; then those it holds by Google's answer (another domain a share
            # with this one reaches), when they run out.
            asked: list[AppUser] = []
            for people in self._audience_people(group_id):
                pool = [others[e] for e in people if e in synced and e in others and e not in holder_emails]
                asked += secrets.SystemRandom().sample(pool, min(AUDIENCE_PROBES - len(asked), len(pool)))
            refused = False
            for other in asked:
                answer = await self._audience_member_can_open(record, other, owner_sources)
                if answer:
                    return True
                refused |= answer is False
            if asked and not refused:
                unanswered.append(group_id)
            elif group_id not in self._audience_members and (not refused or self._listing_cut):
                # Who the group holds is unknown (its write failed): nobody else asked is not nobody.
                unanswered.append(group_id)
            # Whatever the people asked said: one "not found" speaks for its own domain's people, and a cut listing
            # does not show all of them, so the people it left out still make the answer unknown.
            may_open |= self._audience_members.get(group_id, set())
        if unanswered:
            raise _RemovalUndecided(
                f"No one asked of {', '.join(unanswered)} answered whether {record.record_name} can still be opened"
            )
        self._raise_if_cut_listing_left_out(record, may_open, removed_for)
        return False

    def _raise_if_cut_listing_left_out(self, record: Record, may_open: set[str], removed_for: AppUser | None) -> None:
        """On a cut user listing, people it left out were not asked whether they can open the file, so "nobody can"
        is not known: raise, and the change is read again on a complete listing. Only the account's own people who
        are not known to be unable to sign in count."""
        if not self._listing_cut:
            return
        domains = self._account_domains
        left_out = sorted(
            e for e in may_open
            if e and e not in self.synced_user_emails and (not removed_for or e != (removed_for.email or "").lower())
            and not self._is_inactive_email(e) and (domains is None or _email_domain(e) in domains)
        )
        if left_out:
            raise _RemovalUndecided(
                f"The user listing was cut, and {len(left_out)} people it left out may still open {record.record_name}"
            )

    def _audience_people(self, group_id: str) -> tuple[list[str], list[str]]:
        """The people an audience group holds, as (those it always holds: everyone listed for "anyone" shares, the
        listed people on a domain for its shares; the others it holds as last written, such as the people of each
        domain Google showed a share with it reaches)."""
        domain = group_id.removeprefix(DOMAIN_MEMBERS_GROUP_PREFIX) if group_id != ALL_MEMBERS_GROUP_ID else None
        own = sorted(
            e for u in self.synced_users
            if (e := (u.email or "").lower()) and (domain is None or _email_domain(e) == domain)
        )
        return own, sorted(self._audience_members.get(group_id, set()) - set(own))

    async def _audience_member_can_open(
        self, record: Record, user: AppUser, sources: dict[str, GoogleDriveDataSource], *, trashed_opens: bool = False
    ) -> bool | None:
        """Whether a person of an audience can open the file. Only "not found" (or the trash, unless ``trashed_opens``)
        is a no: a refusal can come from the person's own settings, such as Drive turned off for them. None for that
        and any other error."""
        state = await self._audience_member_state(record, user, sources)
        return None if state is None else state == "open" or (trashed_opens and state == "trashed")

    async def _audience_member_state(
        self, record: Record, user: AppUser, sources: dict[str, GoogleDriveDataSource]
    ) -> str | None:
        """`_audience_member_can_open` with the trash told apart: "open", "trashed", "not_found", or None."""
        try:
            source = sources.get(user.email) or await self._build_user_drive_data_source(user)
            sources[user.email] = source
            metadata = await source.files_get(fileId=record.external_record_id, supportsAllDrives=True, fields="id, trashed")
        except HttpError as e:
            if e.resp.status == HttpStatusCode.NOT_FOUND.value:
                return "not_found"
            self.logger.warning(f"Could not ask a person of its audience whether they can open {record.record_name}: {e}")
            return None
        except Exception as e:
            self.logger.warning(f"Could not ask a person of its audience whether they can open {record.record_name}: {e}")
            return None
        return "trashed" if metadata.get("trashed") else "open"

    async def _user_can_open(
        self, record: Record, user: AppUser, sources: dict[str, GoogleDriveDataSource], *, trashed_opens: bool = False
    ) -> bool:
        state = await self._file_state_for(record, user, sources)
        return state == "open" or (trashed_opens and state == "trashed")

    async def _file_state_for(
        self, record: Record, user: AppUser, sources: dict[str, GoogleDriveDataSource]
    ) -> str:
        """"open", "trashed", or "unable" (not found, or a known permission refusal) for this user; any other failure
        raises."""
        source = sources.get(user.email)
        if source is None:
            source = await self._build_user_drive_data_source(user)
            sources[user.email] = source
        try:
            metadata = await source.files_get(
                fileId=record.external_record_id, supportsAllDrives=True, fields="id, trashed"
            )
        except HttpError as e:
            if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                return "unable"
            raise
        return "trashed" if metadata.get("trashed") else "open"

    async def _owner_reports_file_gone(
        self, record: Record, owner_sources: dict[str, GoogleDriveDataSource]
    ) -> bool:
        owner_email = await self.data_entities_processor.get_record_owner_source_user_email(
            record.id, raise_on_error=True
        )
        # A suspended owner can't be impersonated, and an owner outside the Workspace
        # can't be asked at all.
        owner = next(
            (
                u for u in self.synced_users
                if u.is_active and owner_email and u.email.lower() == owner_email.lower()
            ),
            None,
        )
        if owner is None:
            return False
        source = owner_sources.get(owner.email)
        if source is None:
            source = await self._build_user_drive_data_source(owner)
            owner_sources[owner.email] = source
        try:
            metadata = await source.files_get(
                fileId=record.external_record_id, supportsAllDrives=True, fields="id, trashed"
            )
        except HttpError as e:
            if e.resp.status == HttpStatusCode.NOT_FOUND.value:
                return True
            if is_permission_denied_403(e):
                self.logger.info(
                    f"{owner.email} can no longer open {record.record_name}; keeping the record"
                )
                return False
            raise
        return bool(metadata.get("trashed"))

    async def _delete_trashed_records(
        self, drive_data_source: GoogleDriveDataSource, **list_params: object
    ) -> None:
        """Delete the stored records of files that are now in the trash.

        A full sync starts a fresh changes feed, so a file trashed since the last
        checkpoint is never reported as a change, and the listing leaves the trash out.
        A failed page raises, so the new start token is not saved.
        """
        page_token: str | None = None
        while True:
            params: dict[str, object] = {
                "q": "trashed = true",
                "fields": "nextPageToken, files(id)",
                **list_params,
            }
            if page_token:
                params["pageToken"] = page_token
            response = await drive_data_source.files_list(**params)
            for item in response.get("files", []):
                await self._delete_gone_item(item.get("id"))
            page_token = response.get("nextPageToken")
            if not page_token:
                break

    async def _delete_gone_item(self, file_id: str | None) -> None:
        """Delete the record of a file that is in the trash or deleted, if one was synced."""
        if not file_id:
            return
        record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=file_id
        )
        if record is not None:
            await self._delete_record_tree(record)
        else:  # in the trash or deleted for everyone; its kind is not known: a folder, for what may be below it
            _record_withdrawal(file_id, _Withdrawal.DELETED, folder=True)

    async def _delete_record_tree(self, record: Record) -> None:
        """Delete a record; a folder takes the records under it along."""
        self.logger.info("Deleting record: %s", record.record_name)
        if record.mime_type in FOLDER_MIME_TYPES:
            await self.data_entities_processor.on_records_deleted_cascade(
                [record.id], self.connector_id, include_trashed_roots=True
            )
        else:
            await self.data_entities_processor.on_record_deleted(record_id=record.id)
        _record_withdrawal(record.external_record_id, _Withdrawal.DELETED, folder=record.mime_type in FOLDER_MIME_TYPES)

    def _sync_filters_key(self) -> str:
        return json.dumps(
            sorted(
                (f.model_dump(mode="json") for f in self.sync_filters.filters),
                key=lambda f: str(f.get("key")),
            ),
            sort_keys=True,
        )

    def _unresolved_filter_folders(self) -> set:
        """Selected folders whose subtree is unknown, as opposed to ones no user can see."""
        invisible = self._folders_probed - self._blocked_folder_ids - self._expanded_folder_ids
        return self._pending_folder_expansions() - invisible

    @staticmethod
    def _epoch_ms_to_iso(epoch_ms: int | None) -> str | None:
        if not epoch_ms:
            return None
        return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).isoformat()

    def _record_passes_sync_filters(self, record: Record) -> bool:
        """Check a stored record against the sync filters, the way a listed file is checked.

        A file at the top of a drive is stored with no parent, so its drive's root folder
        stands in for it.
        """
        group_id = record.external_record_group_id
        is_shared_drive = group_id in self._listed_shared_drive_ids or group_id in self._foreign_drive_ids_filtered
        if is_shared_drive and not self._pass_drive_ids_filter(group_id):
            return False
        parent = record.parent_external_record_id or group_id
        # A stored folder is text/directory; the filters know a folder by Google's type.
        mime_type = (
            MimeTypes.GOOGLE_DRIVE_FOLDER.value
            if record.mime_type in FOLDER_MIME_TYPES
            else record.mime_type
        )
        metadata = {
            "id": record.external_record_id,
            "name": record.record_name,
            "fileExtension": getattr(record, "extension", None),
            "mimeType": mime_type,
            "parents": [parent] if parent else [],
            "createdTime": self._epoch_ms_to_iso(record.source_created_at),
            "modifiedTime": self._epoch_ms_to_iso(record.source_updated_at),
        }
        tracked_folder_ids = self._tracked_folder_ids if self._folder_seed_ids else None
        return (
            pass_folder_filter(metadata, tracked_folder_ids)
            and self._pass_date_filters(metadata)
            and self._pass_extension_filter(metadata)
        )

    async def _remove_records_outside_filters(self) -> None:
        """Delete the records the sync filters leave out, once after they change.

        Narrowing a filter stops the files it excludes from syncing, but not the ones
        synced before. Editing the filters clears the sync points, so the first run
        after an edit checks every stored record against them. A folder that still
        holds records is kept, so the tree still leads to the selected folders.

        Nothing is removed while a selected folder could not be read, since its
        subtree is unknown. The filters are recorded as applied only once every
        delete went through, so a failure is retried next run.
        """
        filters_key = self._sync_filters_key()
        applied = await self.drive_delta_sync_point.read_sync_point(FILTER_CLEANUP_SYNC_POINT_KEY)
        if (applied or {}).get("filters") == filters_key:
            return
        if all(f.is_empty() for f in self.sync_filters.filters):
            await self.drive_delta_sync_point.update_sync_point(
                FILTER_CLEANUP_SYNC_POINT_KEY, {"filters": filters_key}
            )
            return
        if self._folder_seed_ids and self._unresolved_filter_folders():
            self.logger.warning(
                "Not removing files outside the sync filters yet: some selected folders could "
                "not be read, so what is inside them is unknown. This is tried again next run."
            )
            return

        removed = failed = 0
        excluded_folders: list[Record] = []
        try:
            self._foreign_drive_ids_filtered = await self._tracked_foreign_drive_ids()
            after_key: str | None = None
            while True:
                # Trash included: a trashed file the filters now leave out is removed too.
                page = await self.data_entities_processor.get_records_by_status(
                    connector_id=self.connector_id,
                    status_filters=None,
                    limit=FILTER_CLEANUP_PAGE_SIZE,
                    is_placeholder=False,
                    after_key=after_key,
                    visibility=RecordVisibility.ALL,
                )
                for record in page:
                    if self._record_passes_sync_filters(record):
                        continue
                    if record.mime_type in FOLDER_MIME_TYPES:
                        excluded_folders.append(record)
                        continue
                    try:
                        await self.data_entities_processor.on_record_deleted(record_id=record.id)
                        removed += 1
                    except Exception as e:
                        failed += 1
                        self.logger.warning(f"Failed to remove {record.record_name} outside the sync filters: {e}")
                if len(page) < FILTER_CLEANUP_PAGE_SIZE:
                    break
                after_key = page[-1].id

            # Innermost first: a folder emptied in one pass can empty its parent in the next.
            while excluded_folders:
                kept: list[Record] = []
                for folder in excluded_folders:
                    if await self.data_entities_processor.get_records_by_parent(
                        self.connector_id, folder.external_record_id
                    ):
                        kept.append(folder)
                        continue
                    try:
                        await self.data_entities_processor.on_record_deleted(record_id=folder.id)
                        removed += 1
                    except Exception as e:
                        failed += 1
                        kept.append(folder)
                        self.logger.warning(f"Failed to remove folder {folder.record_name} outside the sync filters: {e}")
                if len(kept) == len(excluded_folders):
                    break
                excluded_folders = kept
        except Exception as e:
            self.logger.error(
                f"Could not finish removing files outside the sync filters: {e}. "
                "This is tried again next run.",
                exc_info=True,
            )
            return

        if removed:
            self.logger.info(f"Removed {removed} records the sync filters now leave out")
        if failed:
            self.logger.warning(
                f"{failed} records outside the sync filters could not be removed; retrying next run"
            )
            return
        await self.drive_delta_sync_point.update_sync_point(
            FILTER_CLEANUP_SYNC_POINT_KEY, {"filters": filters_key}
        )

    def _pending_folder_expansions(self) -> set:
        """
        Folders in scope whose children nobody has successfully listed yet: seeds that
        no user could expand, plus folders some user could see but not enumerate.
        """
        return (self._folder_seed_ids | self._blocked_folder_ids) - self._expanded_folder_ids

    async def _expand_folder_scope(
        self, drive_data_source: GoogleDriveDataSource
    ) -> None:
        """
        Grow the run-wide folder scope with everything the caller's impersonated user
        can enumerate.

        Drive folder visibility is per user, and the admin-impersonated service account
        has no more content access than any other user, so a folder can only be walked
        through someone who can actually list it. The resulting subtree is a property of
        the source rather than of the viewer, so it is shared across users: each folder
        is expanded once per run, and folders this user cannot list are left blocked for
        a later user to pick up.
        """
        if not self._folder_seed_ids:
            return

        get_data_source = static_data_source_provider(drive_data_source)

        async with self._folder_scope_lock:
            frontier: List[str] = []
            drive_id_by_folder: dict = {}
            for folder_id in sorted(self._pending_folder_expansions()):
                try:
                    probe = await probe_can_list_children(
                        folder_id, get_data_source, self.logger
                    )
                except HttpError as e:
                    if not is_unrecognised_403(e):
                        raise
                    # Another user may still list it; the caller settles it once all have tried.
                    self._folder_probe_403s.setdefault(folder_id, e)
                    continue
                self._folders_probed.add(folder_id)
                if probe is None:
                    continue
                listed_id = adopt_shortcut_seed_target(
                    folder_id, probe, self._folder_seed_ids, self._tracked_folder_ids
                )
                self._folders_probed.add(listed_id)
                if not probe.can_list_children:
                    self._blocked_folder_ids.add(listed_id)
                    continue
                frontier.append(listed_id)
                drive_id_by_folder[listed_id] = probe.drive_id

            if not frontier:
                return

            expansion = await build_tracked_folder_ids(
                frontier,
                get_data_source,
                self.logger,
                already_expanded=self._expanded_folder_ids,
                drive_id_by_folder=drive_id_by_folder,
            )

            self._tracked_folder_ids |= expansion.tracked
            self._expanded_folder_ids |= expansion.expanded
            self._blocked_folder_ids = (
                self._blocked_folder_ids | expansion.blocked
            ) - self._expanded_folder_ids

            self.logger.info(
                f"📁 Expanded {len(expansion.expanded)} folder(s) into "
                f"{len(expansion.tracked)} tracked folder(s); "
                f"{len(self._tracked_folder_ids)} tracked in total, "
                f"{len(self._blocked_folder_ids)} awaiting a user who can list them"
            )

    async def _set_people_from_grants(
        self,
        record: FileRecord,
        metadata: dict,
        permissions: list | None,
        user_email: str | None,
        data_source: GoogleDriveDataSource | None,
    ) -> None:
        """Owners, author, last modifier and the people the item was shared with directly, from its whole list.
        Left as they are (shared_with None: keep what is stored) when the list was not read whole."""
        grants = getattr(permissions, "user_grants", None)
        if grants is None:
            return
        grants = self._with_known_addresses(grants)
        people = drive_file_people(metadata, grants)
        set_drive_people(record, people)
        allowed = getattr(permissions, "allowed_email", None)
        if allowed is not None:
            # A shared drive's restrictions cut some of the listed people out; they cannot open the item.
            grants = [g for g in grants if not g.get("emailAddress") or allowed(g["emailAddress"])]
        details = bool(getattr(permissions, "grant_details_seen", False))
        parent_grants: list[dict] | None = None
        # My Drive shares are decided by the owner's sync only: a reader's view of the folder may differ,
        # and the edges would follow whichever sync ran last.
        if not details and metadata.get("ownedByMe"):
            parent_id = (metadata.get("parents") or [None])[0]
            if metadata.get("inheritedPermissionsDisabled") or not parent_id:
                # A limited-access item inherits nothing: every grant it lists was made on it.
                parent_grants = []
            else:
                parent_grants = await self._parent_grants(parent_id, user_email, data_source)
        record.shared_with = drive_shared_with(
            grants,
            owner_ids={o.source_id for o in people.owners if o.source_id},
            parent_grants=parent_grants,
            has_details=details,
        )

    def _with_known_addresses(self, grants: list[dict]) -> list[dict]:
        """The grants, each missing address filled from what an earlier read this run gave the same permission id."""
        for grant in grants:
            if grant.get("id") and grant.get("emailAddress"):
                self._grant_emails_this_run[grant["id"]] = grant["emailAddress"]
        return [
            {**g, "emailAddress": self._grant_emails_this_run[g["id"]]}
            if not g.get("emailAddress") and g.get("id") in self._grant_emails_this_run else g
            for g in grants
        ]

    async def _parent_grants(
        self, parent_id: str, user_email: str | None, data_source: GoogleDriveDataSource | None
    ) -> list[dict] | None:
        """The folder's sharing as this user reads it, once per run; None when it cannot be read whole."""
        key = ((user_email or "").lower(), parent_id)
        if key not in self._parent_grant_cache:
            source = data_source or self.drive_data_source
            grants: list[dict] | None = []
            walk = DrivePageWalk()
            try:
                async for page in iter_drive_pages(
                    source.permissions_list,
                    {"fileId": parent_id, "supportsAllDrives": True, "pageSize": 100,
                     "fields": "nextPageToken, permissions(id, type, role, emailAddress, deleted, view)"},
                    "permissions", self.logger, walk,
                ):
                    grants.extend(page)
            except HttpError as e:
                if not sharing_refused(e):
                    # Not an answer: the item fails, so its checkpoint holds and it is read again.
                    raise
                self.logger.debug(f"Sharing of folder {parent_id} not readable: {e}")
                grants = None
            # A partial list read as the folder's would turn inherited grants into direct shares.
            self._parent_grant_cache[key] = None if walk.incomplete else (grants or None)
        return self._parent_grant_cache[key]

    async def _process_drive_item(
        self,
        metadata: dict,
        user_id: str,
        user_email: str,
        drive_id: str,
        is_shared_drive: bool = False,
        drive_data_source: GoogleDriveDataSource | None = None,
        tracked_folder_ids: Optional[set] = None,
        *,
        bypass_folder_filter: bool = False,
        force_shared_with_me: bool = False,
        raise_on_failure: bool = False,
    ) -> Optional[RecordUpdate]:
        """
        Process a single Google Drive file and detect changes.

        A failure is counted on the sync ledger and answered with None; with ``raise_on_failure`` it is raised
        as well, so a caller outside a sync can tell it from "nothing to do" without reading shared counts.

        Args:
            metadata: Google Drive file metadata dictionary
            user_id: The user's account ID
            user_email: The user's email
            drive_id: The drive ID
            is_shared_drive: Whether this file is from a shared drive
            tracked_folder_ids: Folder scope for this run, or None to sync everything
            bypass_folder_filter: Skip the folder-scope check. Only the placeholder
                sweep sets this: the ancestors it backfills are by definition
                outside the tracked subtree and would otherwise be rejected.
            force_shared_with_me: Treat the item as shared-with-me regardless of the
                `shared` flag. Drive leaves `shared` unpopulated on shared drive items,
                so the shared-with-me paths would otherwise misclassify every item they
                fetch.

        Returns:
            RecordUpdate object or None if entry should be skipped
        """
        try:

            file_id = metadata.get("id")
            if not file_id:
                return None

            # Apply Folder Filter
            if not bypass_folder_filter and not pass_folder_filter(metadata, tracked_folder_ids):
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

            # Get existing record from the database
            existing_record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=file_id
            )

            # Detect changes
            is_new = existing_record is None
            is_updated = False
            metadata_changed = False
            content_changed = False
            permissions_changed = False
            parent_changed = False

            if existing_record:

                if existing_record.record_name != metadata.get("name", "Untitled"):
                    metadata_changed = True
                    is_updated = True

                if drive_content_changed(existing_record, metadata):
                    is_updated = True
                    content_changed = await self._content_changed(existing_record, metadata, drive_data_source or self.drive_data_source)

                parent_external_record_id = (metadata.get("parents") or [None])[0]
                parent_changed = parent_external_record_id != existing_record.parent_external_record_id

            # Determine if it's a file or folder
            mime_type = metadata.get("mimeType", "")
            is_file = mime_type != MimeTypes.GOOGLE_DRIVE_FOLDER.value

            # Determine indexing status - shared files are not indexed by default
            is_shared = metadata.get("shared", False) or force_shared_with_me

            # Decided by ownership: Drive reports shared=false for items nested in a shared
            # folder, so the owner's pass and a sharee's pass would keep moving the item.
            # Shared drive items have no owners; only the shared-with-me paths force them.
            owners = metadata.get("owners") or []
            owner_emails = {owner["emailAddress"].lower() for owner in owners if owner.get("emailAddress")}
            is_shared_with_me = force_shared_with_me or (
                not metadata.get("driveId")
                and bool(owner_emails)
                and (user_email or "").lower() not in owner_emails
            )

            if not is_shared_drive and not is_shared_with_me:
                if existing_record and existing_record.external_record_group_id is None:
                    is_updated = True
                    metadata_changed = True

            # Get timestamps
            created_time = metadata.get("createdTime")
            modified_time = metadata.get("modifiedTime")
            timestamp_ms = get_epoch_timestamp_in_ms()
            source_created_at = int(parse_timestamp(created_time)) if created_time else timestamp_ms
            source_updated_at = int(parse_timestamp(modified_time)) if modified_time else timestamp_ms

            file_extension = resolve_extension(metadata)

            parent_external_record_id = (metadata.get("parents") or [None])[0]

            people = drive_file_people(metadata)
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
            set_drive_people(file_record, people)
            held = held_metadata(existing_record)
            if apply_source_metadata(file_record, existing_record, self._drive_metadata.fields_for(metadata, held)):
                is_updated = True
                metadata_changed = True

            if existing_record and not content_changed:
                self.logger.debug(f"No content change for file {file_record.record_name} setting indexing status as prev value")
                file_record.parsing_status = existing_record.parsing_status
                file_record.indexing_status = existing_record.indexing_status
                file_record.extraction_status = existing_record.extraction_status

            # Shared Drive items always keep their drive as external_record_group_id -
            # individual shares on them are layered on via shared_with_me_record_group_ids below,
            # not by detaching them from the drive.
            if is_shared_with_me and not is_shared_drive:
                # The admin drive listing can miss a drive this run (a new drive, or a
                # short listing) while a member's pass has already filed the item under
                # it. Detaching it here stuck: no feed reports the unchanged item again.
                grant_drive_id = metadata.get("driveId")
                keeps_its_drive = (
                    bool(grant_drive_id)
                    and existing_record is not None
                    and existing_record.external_record_group_id == grant_drive_id
                    and self._pass_drive_ids_filter(grant_drive_id)
                )
                file_record.external_record_group_id = grant_drive_id if keeps_its_drive else None
                if keeps_its_drive and parent_external_record_id == grant_drive_id:
                    file_record.parent_external_record_id = None
                    file_record.parent_record_type = None

            item_shared_drive_id = metadata.get("driveId")
            in_its_shared_drive = bool(item_shared_drive_id) and (
                file_record.external_record_group_id == item_shared_drive_id
            )
            # Moved into this shared drive from another one. A My Drive item shared with this user is filed under no
            # group on a grantee's pass (above), which is not a move.
            moved_between_drives = bool(item_shared_drive_id) and existing_record is not None and (
                existing_record.external_record_group_id not in (None, item_shared_drive_id)
            )
            if (
                (is_shared_with_me or item_shared_drive_id)
                and existing_record is not None
                and not metadata.get("parents")
                # The old drive's folder is not its parent any more: kept, its inherit edge would leave the old
                # drive's members reading it.
                and not moved_between_drives
            ):
                # Drive leaves out `parents` when the grantee cannot see the folder; that
                # is not a move to the drive's root, and writing it as one dropped the
                # folder edge that no later member pass puts back. The same holds for a
                # My Drive item: the owner's pass files it, a grantee's must not unfile it.
                file_record.parent_external_record_id = existing_record.parent_external_record_id
                file_record.parent_record_type = existing_record.parent_record_type
                parent_changed = False

            # Filing an item under its shared drive is a placement change the permission
            # path never writes: once the grantee's 0S: edge exists it skips the record,
            # so an item a grantee stored standalone stayed out of its drive.
            joins_its_drive = (
                in_its_shared_drive
                and existing_record is not None
                and existing_record.external_record_group_id != item_shared_drive_id
            )
            if parent_changed or joins_its_drive:
                is_updated = True
                metadata_changed = True

            # Handle Permissions - fetch new permissions
            new_permissions = []
            old_permissions = []
            individually_shared_emails: List[str] = []

            try:
                # Fetch permissions for this file using the provided drive_data_source
                # If drive_data_source is provided, use it; otherwise fall back to service account
                limited_access = bool(metadata.get("inheritedPermissionsDisabled"))
                item_drive_id = metadata.get("driveId")
                if (
                    limited_access and item_drive_id and existing_record is not None
                    # Another organization's drive is not the admin's to list, as in the reader's read below.
                    and item_drive_id in self._listed_shared_drive_ids
                    and metadata.get("mimeType") == MimeTypes.GOOGLE_DRIVE_FOLDER.value
                    and file_id not in self._limited_subtrees.get(item_drive_id, ())
                    and (
                        item_drive_id in self._upgrade_drives
                        or await self.data_entities_processor.inheritance_when_unreadable(
                            CollectionNames.RECORDS.value, existing_record.id
                        )
                    )
                ):
                    # It turned limited (it still inherits as stored): the changes feed reports it alone, so what
                    # its descendants hold for members it now cuts out is checked once the run has written it.
                    self._limited_subtrees.setdefault(item_drive_id, set()).add(file_id)
                    await self._queue_limited_subtree(item_drive_id, file_id)
                elif (
                    # Another organization's folder that turned limited: no Manager of it lists the members it now
                    # cuts out, so each member's own grant below it is checked with Google once the run is written.
                    # Its stored inheritance cannot tell (a folder only Viewers wrote has none), so the folders known
                    # to be limited are stored: one newly limited is queued, before its inheritance changes, so a run
                    # that stops first leaves the check to the next one; a failed save fails the item.
                    item_drive_id and existing_record is not None
                    and item_drive_id not in self._listed_shared_drive_ids
                    and metadata.get("mimeType") == MimeTypes.GOOGLE_DRIVE_FOLDER.value
                    and await self._note_foreign_folder_limited(item_drive_id, str(file_id), limited=limited_access)
                ):
                    self._foreign_limited_folders.add((item_drive_id, str(file_id)))
                read_as = {
                    "inherited_permissions_disabled": limited_access,
                    "inherits_from_drive": not item_drive_id or file_record.external_record_group_id == item_drive_id,
                    "item_drive_id": item_drive_id,
                }
                # Another organization's item whose folder is hidden from this reader and not known: it is taken off
                # the drive's group below, so the grants stored keep its Managers, who reach it through the drive.
                keep_managers = bool(
                    item_drive_id and item_drive_id not in self._listed_shared_drive_ids
                    and not metadata.get("parents") and not file_record.parent_external_record_id
                ) and await self._admin_sees_drive(item_drive_id) is False
                try:
                    new_permissions, is_fallback_permissions, individually_shared_emails = await self._fetch_permissions(
                        file_id,
                        keep_managers=keep_managers,
                        is_drive=False,
                        user_email=user_email,
                        drive_data_source=drive_data_source,
                        can_list_children=bool((metadata.get("capabilities") or {}).get("canListChildren")),
                        can_share=bool((metadata.get("capabilities") or {}).get("canShare")),
                        item_is_stored=existing_record is not None,
                        **read_as,
                    )
                    list_read = True
                except _EmptyPermissionList:
                    if item_drive_id:
                        raise
                    read = await self._permissions_as_owner(file_id, metadata, user_email, limited_access=limited_access)
                    list_read = read is not None
                    if read is None:
                        read = await self._proven_grants_after_held_runs(file_id, metadata, user_email)
                    if read is None:
                        raise
                    new_permissions, is_fallback_permissions, individually_shared_emails = read
                if list_read and not is_fallback_permissions:  # a new item may have been counted too
                    await self._forget_empty_list_runs(file_id)
                member_reads_through_drive = keeps_own_grant = False
                # A drive this Workspace does not hold is not the admin's to list: its reader's own result stands.
                in_scope = bool(item_drive_id) and item_drive_id in self._listed_shared_drive_ids
                reader_lists = bool((metadata.get("capabilities") or {}).get("canShare")) or (
                    in_scope and (user_email or "").lower() in await self._drive_sharing_readers(item_drive_id)
                )
                if in_scope and (is_fallback_permissions or not reader_lists):
                    # Commenters and Viewers "can't access detailed file permissions", so whatever list they get is
                    # not the item's (https://developers.google.com/workspace/drive/api/guides/ref-roles); a member
                    # who can read sharing reads it instead.
                    managed = await self._permissions_as_drive_manager(file_id, item_drive_id, user_email, read_as)
                    if managed is not None:
                        new_permissions, is_fallback_permissions, individually_shared_emails = managed
                    elif not is_fallback_permissions:
                        # Nobody can read it: only the reader's own access is known.
                        restrict = (await self._restriction_filter(item_drive_id, is_drive=False))[0]
                        own = [Permission(email=user_email, type=PermissionType.READ, entity_type=EntityType.USER)]
                        new_permissions = await restrict(own) if user_email else []
                        is_fallback_permissions, individually_shared_emails = True, []
                    # A stored item whose folder in this drive is not known (moved in, or stored without one, and this
                    # reader is not shown `parents`) is not hung off the drive: that could skip a limited folder above.
                    # The reader's own grant is their access until a read shows where it sits.
                    starts_at_unknown_place = (
                        existing_record is not None and not metadata.get("parents")
                        and (
                            moved_between_drives
                            or (
                                not existing_record.parent_external_record_id
                                and not await self.data_entities_processor.inheritance_when_unreadable(
                                    CollectionNames.RECORDS.value, existing_record.id
                                )
                            )
                        )
                    )
                    if managed is None and not starts_at_unknown_place and read_as["inherits_from_drive"] and user_email and (
                        await self._is_drive_member(item_drive_id, user_email)
                    ):
                        # No Manager can list it: a member reaches it from the drive through the folders above, as in
                        # Drive, so a limited folder cuts them out; a grant of their own would outlast that. One who
                        # edits it while the drive makes them less than a writer holds a share of their own (or a
                        # group's) that gives more than the drive: their stored grant stays.
                        # shortcut: a member cut out by a limited folder whose own grant on this item is no more than
                        # their drive role loses it here, and a folder turning limited takes every member's own grant
                        # below it whatever its role (`_clear_cut_out_grants_below`), since only a Manager can list
                        # them; an active Manager on the drive avoids both.
                        new_permissions, member_reads_through_drive = [], True
                        keeps_own_grant = bool((metadata.get("capabilities") or {}).get("canEdit")) and (
                            PERMISSION_HIERARCHY.get(await self._drive_role_of(item_drive_id, user_email) or "", 0)
                            < PERMISSION_HIERARCHY[PermissionType.WRITE.value]
                        )
                if is_fallback_permissions:
                    permissions_changed = False
                    if limited_access:
                        # Its own metadata says it inherits nothing, whatever the list held. Its stored grants stay:
                        # on a shared drive item they are its own (what it inherits is not stored on it), and a writer
                        # may have just written them.
                        file_record.inherit_permissions = False
                        if existing_record is not None:
                            await self.data_entities_processor.stop_inheriting_permissions(
                                existing_record.id, self.connector_id
                            )
                    elif member_reads_through_drive:
                        file_record.inherit_permissions = True
                    elif moved_between_drives:
                        # What it inherited in the old drive says nothing of the new one.
                        file_record.inherit_permissions = False
                    else:
                        file_record.inherit_permissions = await self.data_entities_processor.inheritance_when_unreadable(
                            CollectionNames.RECORDS.value, existing_record.id if existing_record else None
                        )
                    if existing_record is not None:
                        if new_permissions:
                            # The reader's own grant is a read grant whatever their role: it never lowers a role they
                            # hold, such as one a group's split gave them (`_drop_grants_the_drive_keeps_out`).
                            held = (await self.data_entities_processor.get_roles_on_record(existing_record.id))[0]
                            if raising := [
                                p for p in new_permissions
                                if _role_rank(p) > _role_rank(None, held.get((p.email or "").lower()))
                            ]:
                                await self.data_entities_processor.add_permission_to_record(existing_record, raising)
                                _note_grants(raising)
                        elif user_email and member_reads_through_drive and not keeps_own_grant:
                            # They reach it from the drive (a grant of their own, from an earlier sync, would outlast a
                            # limited folder): their own stored grant goes, everyone else's stays.
                            await self.data_entities_processor.delete_permission_from_record(
                                existing_record.id, user_email, self.connector_id
                            )
                        await self._drop_grants_the_drive_keeps_out(existing_record, item_drive_id)
                        if (
                            not item_drive_id
                            and not owner_emails & await self._synced_user_emails()
                            and existing_record.id not in self._holders_checked
                        ):
                            # Nobody synced can read this item's sharing again (its owner is suspended or not synced),
                            # so the grants stored from an earlier read are never replaced: each is checked instead.
                            # A check that fails is listed and asked again on later runs; the item is still written,
                            # so one undecided answer does not hold the reader's feed.
                            try:
                                await self._drop_grants_of_people_who_cannot_open(
                                    existing_record, self._holder_sources, skip_email=user_email
                                )
                            except Exception as e:
                                self.logger.warning(
                                    f"Could not check who can still open {existing_record.record_name} "
                                    f"({_failure_summary(e)}); it is checked again on later runs"
                                )
                                await self._park_holder_recheck(file_id, user_email)
                            self._holders_checked.add(existing_record.id)
                        # Written as a metadata update, never as a new record: in a full sync the first write of
                        # a new record replaces its stored grants with the list given, and this user's single
                        # grant is not the file's list. A reader reaching the file first removed everyone else.
                        is_updated = True
                        metadata_changed = True
                else:
                    permissions_changed = True
                    file_record.inherit_permissions = item_inherits_parent(
                        saw_permission_details=bool(getattr(new_permissions, "saw_permission_details", False)),
                        inherited_permissions_disabled=limited_access,
                        is_fallback=False,
                    )
                    if (
                        file_record.inherit_permissions and item_drive_id and not in_scope
                        and not metadata.get("parents") and not file_record.parent_external_record_id
                    ):
                        # Its folder is hidden from this reader and not known: hung off the drive's group it could
                        # skip a limited folder above. They open it through a grant on the item itself, stored here
                        # with the drive's Managers (keep_managers).
                        # Whose drive it is decides that, so an item whose drive is not known yet is not written.
                        seen_by_admin = await self._admin_sees_drive(item_drive_id)
                        if seen_by_admin is None:
                            raise _ItemReadFailed(f"the standing of shared drive {item_drive_id} is not known")
                        if seen_by_admin is False:
                            file_record.inherit_permissions = False
                    if existing_record:
                        is_updated = True

            except Exception as e:
                # Not written without its grants: the caller counts the item as failed and holds the checkpoint.
                self.logger.warning(
                    f"Failed to fetch permissions for file {file_id} ({metadata.get('name', 'unknown')}): {e}"
                )
                raise

            await self._set_people_from_grants(
                file_record, metadata, None if is_fallback_permissions else new_permissions,
                user_email, drive_data_source,
            )

            # Build the set of "Shared with Me" record groups this record belongs to: the current
            # user's own group (personal-drive share) plus, for Shared Drive items, one group per
            # user who was individually granted a "file"-type permission on this item.
            shared_with_me_record_group_ids: List[str] = []
            if is_shared_with_me and user_email:
                shared_with_me_record_group_ids.append(f"0S:{user_email.lower()}")
            if is_shared_drive:
                for shared_email in individually_shared_emails:
                    # Only users in this Workspace domain ever get a "Shared with Me" record group
                    # (created in _create_personal_record_group for self.synced_users). Emails
                    # outside the domain (external/guest accounts) would never resolve, so skip
                    # them here instead of letting every later sync log a permanent "not found".
                    if shared_email.lower() not in self.synced_user_emails:
                        self.logger.debug(
                            "Skipping shared-with-me link for %s on file %s. User not part of the synced workspace",
                            shared_email, file_record.record_name
                        )
                        continue
                    group_id = f"0S:{shared_email.lower()}"
                    if group_id not in shared_with_me_record_group_ids:
                        shared_with_me_record_group_ids.append(group_id)

            file_record.shared_with_me_record_group_ids = shared_with_me_record_group_ids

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
            self.logger.error(f"Error processing Google Drive file {metadata.get('id', 'unknown')}: {ex}", exc_info=True)
            self._sync_ledger.fail_item(metadata.get("id"))
            if (failed := _failed_items.get()) is not None and metadata.get("id"):
                failed.add(str(metadata["id"]))
            await self._stop_inheriting_of_unreadable_limited_item(metadata)
            if raise_on_failure:
                raise _ItemReadFailed(str(metadata.get('id', 'unknown'))) from ex
            return None

    async def _stop_inheriting_of_unreadable_limited_item(self, metadata: dict) -> None:
        """An item that is limited-access, whose permissions could not be read, inherits nothing: that is known from
        its own metadata, not from the unreadable list. What a folder above it shares (a discoverable share's audience
        included) must stop reaching it now. Its own stored grants stay, and the next successful read rewrites
        everything.

        A My Drive item's permission list also names what it inherits, so its stored audience grants may have come
        from above. An audience group a record above it also holds (every one, when that cannot be read) loses its
        grant on the item until the next successful read. One nothing above holds is the item's own share and
        stays, so an item that is never read again does not lose it for good."""
        file_id = metadata.get("id")
        if not (file_id and metadata.get("inheritedPermissionsDisabled")):
            return
        try:
            existing = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=file_id
            )
            if existing is None:
                return
            await self.data_entities_processor.stop_inheriting_permissions(existing.id, self.connector_id)
            try:
                parent = existing.parent_external_record_id and await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id, external_record_id=existing.parent_external_record_id
                )
                above = await self.data_entities_processor.get_groups_with_access_to_record(parent) if parent else []
                from_above = {g.source_user_group_id for g in above if _is_audience_group(g.source_user_group_id)}
            except Exception as e:
                self.logger.warning(f"Could not read the grants above unreadable limited item {file_id}: {e}")
                await self._load_audience_groups()
                from_above = set(self._audience_groups)
            for group_id in sorted(from_above):
                await self.data_entities_processor.delete_group_permission_from_record(existing.id, group_id, self.connector_id)
        except Exception as e:
            self.logger.error(f"Could not stop the inheritance of unreadable limited item {file_id}: {e}")

    async def _process_drive_items_generator(
        self,
        files: List[dict],
        user_id: str,
        user_email: str,
        drive_id: str,
        is_shared_drive: bool = False,
        drive_data_source: GoogleDriveDataSource | None = None,
        tracked_folder_ids: Optional[set] = None,
        *,
        bypass_folder_filter: bool = False,
        force_shared_with_me: bool = False,
    ) -> AsyncGenerator[Tuple[Optional[FileRecord], List[Permission], RecordUpdate], None]:
        """
        Process Google Drive files and yield records with their permissions.
        Generator for non-blocking processing of large datasets.

        Args:
            files: List of Google Drive file metadata
            user_id: The user's account ID
            user_email: The user's email
            drive_id: The drive ID
            is_shared_drive: Whether these files are from a shared drive
            tracked_folder_ids: Folder scope for this run, or None to sync everything
            bypass_folder_filter: Forwarded to `_process_drive_item`; set only by
                the placeholder sweep.
            force_shared_with_me: Forwarded to `_process_drive_item`; set by the
                shared-with-me paths.
        """
        files = await self._materialize_shortcuts(files, drive_data_source, user_email)
        # A shortcut can resolve into another synced shared drive. That drive's own sync
        # files the target; taking it here would move it into this drive's record group.
        files = [
            f for f in files
            if not ((item_drive := f.get("driveId")) and item_drive != drive_id and item_drive in self._synced_drive_ids)
        ]
        for file_metadata in files:
            try:
                record_update = await self._process_drive_item(
                    file_metadata,
                    user_id,
                    user_email,
                    drive_id,
                    is_shared_drive=is_shared_drive,
                    drive_data_source=drive_data_source,
                    tracked_folder_ids=tracked_folder_ids,
                    bypass_folder_filter=bypass_folder_filter,
                    force_shared_with_me=force_shared_with_me,
                )
                if record_update and record_update.record:
                    self._sync_ledger.see(record_update.record.external_record_id)
                    files_disabled = not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
                    shared_disabled = record_update.record.is_shared and not record_update.record.shared_with_me_record_group_ids and not self.indexing_filters.is_enabled(IndexingFilterKey.SHARED, default=True)
                    shared_with_me_disabled = record_update.record.shared_with_me_record_group_ids and not self.indexing_filters.is_enabled(IndexingFilterKey.SHARED_WITH_ME, default=True)
                    if (
                        files_disabled
                        or shared_disabled
                        or shared_with_me_disabled
                        or is_not_exportable(record_update.record.mime_type)
                    ):
                        record_update.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

                    yield (record_update.record, record_update.new_permissions or [], record_update)
                await asyncio.sleep(0)
            except Exception as e:
                self.logger.error(f"Error processing item in generator: {e}", exc_info=True)
                continue

    async def _handle_record_updates(self, record_update: RecordUpdate) -> None:
        """Handle different types of record updates (new, updated, deleted)."""
        try:
            if record_update.is_deleted:
                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=record_update.external_record_id
                )
                if existing_record is None:
                    self.logger.debug(
                        f"Received delete for untracked external id {record_update.external_record_id}; nothing to delete"
                    )
                    return
                await self._delete_record_tree(existing_record)
            elif record_update.is_new:
                self.logger.info(f"New record detected: {record_update.record.record_name}")
            elif record_update.is_updated:
                if record_update.metadata_changed:
                    self.logger.info(f"Metadata changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_record_metadata_update(record_update.record)

                if record_update.permissions_changed:
                    self.logger.info(f"Permissions changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_updated_record_permissions(
                        record_update.record,
                        record_update.new_permissions
                    )
                    _note_grants(record_update.new_permissions or [])

                if record_update.content_changed:
                    self.logger.info(f"Content changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_record_content_update(record_update.record)

        except Exception as e:
            # Raised: the change's checkpoint must not move past a write that did not land.
            self.logger.error(f"Error handling record updates: {e}", exc_info=True)
            raise

    async def _sweep_placeholder_records(
        self,
        user_id: str,
        user_email: str,
        drive_data_source: GoogleDriveDataSource,
        personal_drive_id: str,
        synced_drive_ids: set,
    ) -> None:
        """Backfill the ancestor breadcrumb for placeholder stubs left unreconciled.

        The folder_ids filter doesn't respect hierarchy: a selected folder is synced
        while its Drive ancestors are filtered out, leaving stubs keyed by the
        ancestors' file ids with no real name, url or permissions.

        Stubs are swept per record group, because a Drive item's permissions depend on
        whether its group is a shared drive. Only the drives this user just synced are
        considered: a stub in someone else's My Drive is unreadable here and is picked
        up by the sweep of a user who can reach it.

        On a full sync under the folder filter, ancestors an earlier sweep already made
        real are walked too: the listing skips them, so unless they are rewritten here
        the stale-record cleanup deletes them and the selected folders lose their path.
        """
        if not synced_drive_ids:
            return

        await self._relink_seeds_with_new_parents(
            user_id, user_email, drive_data_source, personal_drive_id
        )
        rewrite_real_ancestors = bool(self._folder_seed_ids) and not self._sync_ledger.incremental
        seeds = await self.data_entities_processor.get_placeholder_records(self.connector_id)
        if rewrite_real_ancestors:
            seeds = [*seeds, *await self._out_of_scope_seed_parents(synced_drive_ids)]
        # An ancestor an earlier user's sweep could not read is tried again from here: the records below it that
        # sweep wrote are seen, so this walk would stop at them and never reach it.
        seen_seeds = {seed.external_record_id for seed in seeds}
        for external_id in sorted(self._sync_ledger.kept_ancestors - self._sync_ledger.seen - seen_seeds):
            kept = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=external_id
            )
            if kept is not None:
                seeds.append(kept)
        if not seeds:
            return

        # get_placeholder_records scopes by the internal record group key, but a
        # connector only knows external Drive ids, hence the client-side narrowing.
        seeds_by_drive: Dict[str, List[Record]] = {}
        for seed in seeds:
            # A stub above a shared-with-me item has no record group; it is reached, if at
            # all, through this user's own view, and _process_drive_item files it correctly.
            group_id = seed.external_record_group_id or personal_drive_id
            if group_id in synced_drive_ids:
                seeds_by_drive.setdefault(group_id, []).append(seed)

        for group_id, group_seeds in seeds_by_drive.items():
            await self._sweep_placeholders_for_drive(
                user_id=user_id,
                user_email=user_email,
                drive_data_source=drive_data_source,
                drive_id=group_id,
                is_shared_drive=group_id != personal_drive_id,
                seeds=group_seeds,
                rewrite_real_ancestors=rewrite_real_ancestors,
            )

    async def _relink_seeds_with_new_parents(
        self,
        user_id: str,
        user_email: str,
        drive_data_source: GoogleDriveDataSource,
        personal_drive_id: str,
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
            static_data_source_provider(drive_data_source),
            DRIVE_WORKSPACE_FILE_GET_FIELDS,
            self.logger,
        ):
            drive_id = metadata.get("driveId")
            update = await self._process_drive_item(
                metadata,
                user_id,
                user_email,
                drive_id or personal_drive_id,
                is_shared_drive=bool(drive_id),
                drive_data_source=drive_data_source,
                tracked_folder_ids=self._tracked_folder_ids,
            )
            if update:
                await self._handle_record_updates(update)

    async def _out_of_scope_seed_parents(self, synced_drive_ids: set) -> List[Record]:
        """Real records directly above a selected folder in these drives that this run did not list."""
        parents: List[Record] = []
        for seed_id in sorted(self._folder_seed_ids):
            seed = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=seed_id
            )
            if seed is None or seed.external_record_group_id not in synced_drive_ids:
                continue
            parent_ext_id = seed.parent_external_record_id
            if not parent_ext_id or parent_ext_id in self._sync_ledger.seen:
                continue
            parent = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=parent_ext_id
            )
            if parent is not None and not parent.is_placeholder:
                parents.append(parent)
        return parents

    async def _sweep_placeholders_for_drive(
        self,
        user_id: str,
        user_email: str,
        drive_data_source: GoogleDriveDataSource,
        drive_id: str,
        seeds: List[Record],
        *,
        is_shared_drive: bool,
        rewrite_real_ancestors: bool = False,
    ) -> None:
        """Walk one record group's stubs up to their real ancestors.

        This is an ancestor-closure walk over child->parent pointers, implemented as a
        frontier BFS with a ``visited`` set (dedup + cycle guard) and a boundary that
        stops at ancestors already materialized as real records or at the drive root:

          - fetch each frontier level from source (bounded concurrency) and sync it as
            a normal folder record — only folders can be parents in Drive, and folders
            carry no content, so nothing out-of-scope becomes indexable;
          - expand to each fetched record's parent, skipping ones already visited or
            already real in the graph, until the frontier drains.

        Reconciliation is keyed by external id and idempotent, so an interrupted sweep
        is completed by the next sync's sweep. With ``rewrite_real_ancestors``, real
        ancestors this run has not listed are walked as well.
        """
        def needs_backfill(record: Record) -> bool:
            if record.is_placeholder:
                return True
            return rewrite_real_ancestors and record.external_record_id not in self._sync_ledger.seen

        visited: set = set()
        frontier: List[Record] = []
        for stub in seeds:
            if stub.external_record_id not in visited:
                visited.add(stub.external_record_id)
                frontier.append(stub)

        total = 0
        while frontier:
            self.logger.info(
                f"📁 Placeholder sweep: backfilling {len(frontier)} ancestor(s) in drive {drive_id}"
            )
            metadata_by_id = await fetch_ancestor_metadata(
                frontier,
                static_data_source_provider(drive_data_source),
                self.logger,
                fields=DRIVE_WORKSPACE_SYNC_FILE_RESOURCE_FIELDS,
                concurrency=ANCESTOR_FETCH_CONCURRENCY,
            )

            backfills: List[Tuple[Record, List[Permission]]] = []
            async for record, permissions, _update in self._process_drive_items_generator(
                list(metadata_by_id.values()),
                user_id,
                user_email,
                drive_id,
                is_shared_drive=is_shared_drive,
                drive_data_source=drive_data_source,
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

    async def _build_user_drive_data_source(self, user: AppUser) -> GoogleDriveDataSource:
        """Build a Drive data source that impersonates the given workspace user."""
        user_drive_client = await GoogleClient.build_from_services(
            service_name="drive",
            logger=self.logger,
            config_service=self.config_service,
            is_individual=False,  # Enterprise connector
            version="v3",
            user_email=user.email,  # Impersonate this user
            connector_instance_id=self.connector_id
        )

        return GoogleDriveDataSource(
            user_drive_client.get_client(), executor=self._drive_executor, resilience=self.resilience
        )

    async def _resolve_folder_scope_across_users(self, users: List[AppUser]) -> None:
        """
        Settle the folder filter's scope before any user starts syncing files.

        Each seed is only enumerable through a user who can list it, so resolving
        lazily during a user's sync would leave earlier users filtering against a
        scope that later users go on to widen. Walking the users up front, stopping
        as soon as nothing is left to expand, gives every user the same complete set.
        """
        stored = await self.drive_delta_sync_point.read_sync_point(FOLDER_FILTER_SYNC_POINT_KEY)
        failing = FolderFailureRuns((stored or {}).get(HELD_FILTER_FOLDERS))

        for user in users:
            if not self._pending_folder_expansions():
                break

            try:
                drive_data_source = await self._build_user_drive_data_source(user)
            except Exception as e:
                self.logger.warning(
                    f"Could not impersonate {user.email} to resolve folder scope: {e}"
                )
                continue

            await self._expand_folder_scope(drive_data_source)

        await self._settle_folder_probe_403s(failing)

        pending = self._pending_folder_expansions()
        # A folder no user got to ask Google about (every impersonation failed) is unknown, not missing.
        # Folders refused with an unrecognised 403 only get here once they are left out for good.
        asked = self._folders_probed | set(self._folder_probe_403s)
        self._unseen_folder_ids = (pending - self._blocked_folder_ids) & asked
        if pending:
            self.logger.warning(
                f"📁 {len(pending)} folder(s) could not be listed by any user, so their "
                f"subtrees are not in scope: {sorted(pending)}"
            )

    async def _settle_folder_probe_403s(self, failing: FolderFailureRuns) -> None:
        """Fail the run over folders nobody could probe for an unrecognised 403, within a limit.

        A folder refused this way is retried on the next run, up to
        MAX_UNRECOGNISED_403_RUNS runs in a row; after that it is left out of scope, like a
        folder no user can see, so it cannot stop file sync for every user for good.
        """
        pending = self._pending_folder_expansions()
        refused = {
            folder_id: error
            for folder_id, error in self._folder_probe_403s.items()
            if folder_id in pending
        }
        for folder_id in failing.folder_ids() - set(refused):
            if folder_id in self._folders_probed or folder_id in self._expanded_folder_ids:
                failing.clear(folder_id)
        failing.keep_only(
            self._folder_seed_ids | self._blocked_folder_ids | self._expanded_folder_ids
        )

        retry_error: HttpError | None = None
        for folder_id, error in sorted(refused.items()):
            runs = failing.record_failure(folder_id)
            if runs < MAX_UNRECOGNISED_403_RUNS:
                self.logger.warning(
                    f"📁 Could not check folder {folder_id} for the folder filter: Google Drive "
                    "refused it with no reason this connector recognises (HTTP 403) for every user who tried. This run "
                    "stops before any files sync so the folder is not dropped by mistake, and it "
                    f"is tried again next run (attempt {runs} of {MAX_UNRECOGNISED_403_RUNS})."
                )
                retry_error = retry_error or error
            else:
                self.logger.error(
                    f"📁 Leaving folder {folder_id} out of the folder filter: Google Drive has "
                    f"refused it with no reason this connector recognises (HTTP 403) on {MAX_UNRECOGNISED_403_RUNS} runs "
                    "in a row, so files sync for everyone without it. Check that at least one "
                    "synced user can open the folder in Google Drive, or remove it from the "
                    "folder filter. It is tried again on every run: once it can be read, new "
                    "changes inside it sync again, and a full sync brings in what it already holds."
                )

        if failing.changed:
            await self.drive_delta_sync_point.update_sync_point(
                FOLDER_FILTER_SYNC_POINT_KEY, {HELD_FILTER_FOLDERS: failing.to_stored()}
            )
        if retry_error is not None:
            raise retry_error

    async def _run_sync_with_yield(self, user: AppUser) -> None:
        """
        Synchronizes Google Drive files for a given user using page token-based approach.
        Consolidates full sync (files_list) and incremental sync (changes_list) in one method.

        Args:
            user: AppUser object containing email, source_user_id, etc.
        """
        try:
            _withdrawals.set(_SyncWithdrawals(user.email.lower()))  # its own task: other users' syncs keep theirs
            self.logger.info(f"Starting Google Drive sync for user {user.email}")

            # 1-2. Create a Drive data source impersonating this user
            user_drive_data_source = await self._build_user_drive_data_source(user)

            # 3. Get user info via about_get to get user's permissionId
            fields = 'user(displayName,emailAddress,permissionId)'
            user_about = await user_drive_data_source.about_get(fields=fields)
            user_permission_id = user_about.get('user', {}).get('permissionId')
            user_about.get('user', {}).get('emailAddress')

            if not user_permission_id:
                self.logger.error(f"Failed to get user permissionId for {user.email}")
                self._sync_ledger.note_incomplete()
                return

            drive_info = await user_drive_data_source.files_get(
                fileId="root",
                supportsAllDrives=True,
                fields=DRIVE_WORKSPACE_FILE_GET_FIELDS,
            )
            drive_id = drive_info.get("id")

            if not drive_id:
                raise HTTPException(
                    status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                    detail="Failed to get drive ID"
                )

            # Folder scope was settled across all users before any file sync started.
            tracked_folder_ids = self._tracked_folder_ids if self._folder_seed_ids else None

            # Drives this user belongs to. sync_shared_drives walks these for them, so
            # their items must not also arrive through the shared-with-me path. Kept
            # per-user rather than run-wide: one member of a drive must not suppress
            # another user's individual grant into it. Unfiltered on purpose, so a drive
            # excluded by the DRIVE_IDS filter is not pulled back in this way either.
            user_drives = await self._list_user_shared_drives(user_drive_data_source)
            try:
                await self._note_foreign_drives_reached(user, user_drives)
            except Exception as e:
                # Bookkeeping for drives of another organization must not cost this user's own sync.
                self._sync_ledger.note_incomplete()
                self.logger.error(f"Foreign shared drives not updated for user {user.source_user_id}: {e}", exc_info=True)
            member_drive_ids = {
                member_drive_id
                for drive in user_drives
                if (member_drive_id := drive.get("id"))
            }

            # 4-7. Sync personal drive
            await self.sync_personal_drive(
                user=user,
                user_drive_data_source=user_drive_data_source,
                user_permission_id=user_permission_id,
                drive_id=drive_id,
                tracked_folder_ids=tracked_folder_ids,
                member_drive_ids=member_drive_ids
            )

            # 8. Sync shared drives that the user is a member of
            synced_shared_drive_ids = await self.sync_shared_drives(
                user=user,
                user_drive_data_source=user_drive_data_source,
                user_permission_id=user_permission_id,
                tracked_folder_ids=tracked_folder_ids,
                user_drives=user_drives
            )

            # 9. Backfill placeholder ancestors that out-of-scope sync filters left
            # unreconciled, limited to the drives this user can actually read.
            await self._sweep_placeholder_records(
                user_id=user_permission_id,
                user_email=user.email,
                drive_data_source=user_drive_data_source,
                personal_drive_id=drive_id,
                synced_drive_ids={drive_id} | synced_shared_drive_ids,
            )

            self.logger.info(f"Completed Google Drive sync for user {user.email}")

        except Exception:
            # The batch that ran this user decides how to report it: once per run for a setup problem.
            raise

    async def sync_personal_drive(
        self,
        user: AppUser,
        user_drive_data_source: GoogleDriveDataSource,
        user_permission_id: str,
        drive_id: str,
        tracked_folder_ids: Optional[set] = None,
        member_drive_ids: Optional[set] = None
    ) -> None:
        """
        Synchronizes personal "My Drive" files for a given user.
        Handles both full sync (when no pageToken exists) and incremental sync (when pageToken exists).

        Args:
            user: AppUser object containing email, source_user_id, etc.
            user_drive_data_source: GoogleDriveDataSource instance for the user
            user_permission_id: User's permission ID from Google Drive
            drive_id: Drive ID
            tracked_folder_ids: Folder scope for this run, or None to sync everything
            member_drive_ids: Shared drives this user belongs to, which sync_shared_drives
                covers for them
        """
        member_drive_ids = member_drive_ids or set()

        # 4. Generate sync point key
        sync_point_key = generate_record_sync_point_key(
            RecordType.DRIVE.value,
            "users",
            user.source_user_id
        )

        # 5. Read sync point to get pageToken (if exists)
        sync_point = await self.drive_delta_sync_point.read_sync_point(sync_point_key)
        page_token = sync_point.get("pageToken") if sync_point else None

        self.logger.info(f"Sync point key: {sync_point_key}")
        self.logger.info(f"Page token: {page_token[:20] if page_token else 'None'}...")

        batch_records = []
        batch_count = 0

        async def settle(file_id: str, removed_drive_id: str | None) -> _Settled:
            if removed_drive_id:  # a shared drive file: its members are asked too
                return await self._apply_shared_drive_removal(
                    file_id, user, removed_drive_id, user_drive_data_source, ask_audience=True
                )
            return await self._settle_by_asking(file_id, user)

        await self._recheck_undecided_removals(self._undecided_key(user), user, user_drive_data_source, settle)

        failures_before = self._sync_ledger.item_failures

        # 6. If pageToken doesn't exist (full sync)
        if not page_token:
            self._sync_ledger.note_full_listing()
            self.logger.info(f"🆕 Starting full sync for user {user.email}")

            # Get start page token for future incremental syncs
            start_token_response = await user_drive_data_source.changes_get_start_page_token()
            start_page_token = start_token_response.get("startPageToken")

            if not start_page_token:
                self.logger.error(f"Failed to get start page token for user {user.email}")
                self._sync_ledger.note_incomplete()
                return

            self.logger.info(f"📋 Start page token: {start_page_token[:20]}...")

            # Fetch all files with pagination using files_list
            current_page_token = None
            seen_page_tokens: set[str] = set()
            total_files = 0
            walk = DrivePageWalk()
            # Items the listing could not settle (failed, or cut to what is known): read again by id from the feed.
            listing_failed = self._track_failed_items()

            while True:
                # Prepare files_list parameters
                list_params = {
                    "q": "trashed = false",
                    "pageSize": 1000,
                    "fields": DRIVE_WORKSPACE_SYNC_FILES_LIST_FIELDS,
                }

                if current_page_token:
                    if current_page_token in seen_page_tokens:
                        raise GoogleDriveError(
                            "Google Drive repeated a page token while listing a user's files"
                        )
                    seen_page_tokens.add(current_page_token)
                    list_params["pageToken"] = current_page_token

                # Fetch files
                self.logger.info(f"📥 Fetching files page (token: {current_page_token[:20] if current_page_token else 'initial'}...)")
                files_response = await user_drive_data_source.files_list(**list_params)

                # A shared drive item is synced by sync_shared_drives or sync_shared_with_me;
                # filing it here would move it into this user's My Drive group.
                files = [f for f in files_response.get("files", []) if not f.get("driveId")]
                if files_response.get("incompleteSearch") is True:
                    self.logger.warning(
                        "Google Drive reported incompleteSearch while listing files for %s",
                        user.email,
                    )
                    walk.incomplete = True

                # Process files using common helper method
                batch_records, batch_count, total_files = await self._process_drive_files_batch(
                    files=files,
                    user_id=user_permission_id,
                    user_email=user.email,
                    drive_id=drive_id,
                    is_shared_drive=False,
                    context_name=f"user {user.email}",
                    batch_records=batch_records,
                    batch_count=batch_count,
                    total_counter=total_files,
                    drive_data_source=user_drive_data_source,
                    tracked_folder_ids=tracked_folder_ids
                )

                # Check for next page
                current_page_token = files_response.get("nextPageToken")
                if not current_page_token:
                    break

            # Process remaining records
            batch_records, batch_count = await self._process_remaining_batch_records(
                batch_records, f"user {user.email}"
            )
            await self._delete_trashed_records(user_drive_data_source)

            # Seed shared-drive items shared individually with this user. Runs before the
            # page token is stored so a failure here replays on the next run instead of
            # being skipped for good; afterwards changes_list carries the deltas.
            holds = SharedFolderWalkHolds(sync_point)
            shared_failed = self._track_failed_items()
            try:
                await self.sync_shared_with_me(
                    user=user,
                    user_drive_data_source=user_drive_data_source,
                    user_permission_id=user_permission_id,
                    drive_id=drive_id,
                    tracked_folder_ids=tracked_folder_ids,
                    member_drive_ids=member_drive_ids,
                    holds=holds,
                    walk=walk,
                )
            except Exception:
                if holds.changes():
                    await self.drive_delta_sync_point.update_sync_point(sync_point_key, holds.changes())
                raise

            hold = hold_again(sync_point) if self._sync_ledger.item_failures > failures_before else None
            if walk.incomplete or hold is not None:
                # Files a partial listing left out are not changes, so the changes feed
                # would never return them; only another full listing can. An item that
                # failed is the same: nothing would bring it back. The ledger already names it.
                if walk.incomplete:
                    self._sync_ledger.note_incomplete()
                if holds.changes() or hold:
                    await self.drive_delta_sync_point.update_sync_point(
                        sync_point_key, {**holds.changes(), **(hold or {})}
                    )
                self.logger.warning(
                    "Full sync listing for %s was incomplete; page token not saved, the next run lists again",
                    user.email,
                )
                return

            # Save start page token to sync point after initial sync. A fresh feed
            # starts every removed change's count over.
            stale_removals = {HELD_REMOVED_CHANGES: []} if (sync_point or {}).get(HELD_REMOVED_CHANGES) else {}
            reseeded = self._reseed_fields(shared_failed, asked=bool((sync_point or {}).get(RESEED_SHARED_WITH_ME)))
            # However many, the start token is saved: past the cap they wait on the user's queue.
            carried, rest = await self._failed_ids_to_carry(user, listing_failed, relisted=True)
            await self.drive_delta_sync_point.update_sync_point(
                sync_point_key,
                {"pageToken": start_page_token, **holds.checkpoint_changes(), **stale_removals,
                 **reseeded, FEED_FAILED_ITEMS: carried, **released(sync_point)}
            )
            await self._trim_feed_queue(user, rest)

            self.logger.info(f"✅ Full sync completed for user {user.email}. Processed {total_files} files. Saved page token: {start_page_token[:20]}...")

        # 7. If pageToken exists (incremental sync)
        else:
            self._sync_ledger.note_incremental()
            self.logger.info(f"🔄 Starting incremental sync for user {user.email}")

            current_page_token = page_token
            total_changes = 0
            owner_sources: dict[str, GoogleDriveDataSource] = {}
            held_removals = FolderFailureRuns(sync_point.get(HELD_REMOVED_CHANGES))
            removal_retry_error: Exception | None = None
            feed_failed = self._track_failed_items()
            feed_retry = [str(i) for i in sync_point.get(FEED_FAILED_ITEMS) or []]
            failures_before_retry = self._sync_ledger.item_failures
            if feed_retry:
                retried = [
                    m for m in await self._fetch_failed_items(feed_retry, user_drive_data_source)
                    if not (m.get("driveId") and m["driveId"] in member_drive_ids)
                ]
                batch_records, batch_count, total_changes = await self._process_drive_files_batch(
                    files=[m for m in retried if not m.get("driveId")],
                    user_id=user_permission_id,
                    user_email=user.email,
                    drive_id=drive_id,
                    is_shared_drive=False,
                    context_name=f"user {user.email}",
                    batch_records=batch_records,
                    batch_count=batch_count,
                    total_counter=total_changes,
                    drive_data_source=user_drive_data_source,
                    tracked_folder_ids=tracked_folder_ids,
                )
                batch_records, batch_count, total_changes = await self._process_shared_with_me_items(
                    items=[m for m in retried if m.get("driveId")],
                    user=user,
                    user_permission_id=user_permission_id,
                    personal_drive_id=drive_id,
                    context_name=f"shared with me for user {user.email}",
                    batch_records=batch_records,
                    batch_count=batch_count,
                    total_counter=total_changes,
                    drive_data_source=user_drive_data_source,
                    tracked_folder_ids=tracked_folder_ids,
                )
            # Read again by id, they are carried by their ids: holding the feed for them would re-read it every run.
            retry_failures = self._sync_ledger.item_failures - failures_before_retry

            while True:
                # Prepare changes_list parameters
                changes_params = {
                    "pageToken": current_page_token,
                    "pageSize": 1000,
                    "includeRemoved": True,
                    "restrictToMyDrive": False,  # Include shared files
                    "supportsAllDrives": True,
                    # Shared drive items are needed for individual grants out of drives this
                    # connector never enumerates; everything else they pull in is dropped below.
                    "includeItemsFromAllDrives": True,
                    "fields": DRIVE_WORKSPACE_SYNC_CHANGES_LIST_FIELDS,
                }

                # Fetch changes
                self.logger.info(f"📥 Fetching changes page (token: {current_page_token[:20]}...)")
                changes_response = await user_drive_data_source.changes_list(**changes_params)

                changes = changes_response.get("changes", [])

                # All non-removed file ids on this page. A newly created subtree reports
                # every node here, so descendants fetched recursively below must skip
                # anything already flowing through this loop.
                changes_ids = {
                    change["file"]["id"]
                    for change in changes
                    if not change.get("removed") and change.get("file") and change["file"].get("id")
                }

                # Extract files from changes
                files = []
                shared_with_me_files = []
                for change in changes:
                    # Shared drive metadata changes carry a `drive` object and no fileId.
                    if change.get("changeType", "file") != "file":
                        continue

                    is_removed = change.get("removed", False)
                    file_metadata = change.get("file")

                    if is_removed:
                        error = await self._apply_removed_change(
                            change, user, owner_sources, held_removals, sync_point_key
                        )
                        removal_retry_error = removal_retry_error or error
                        continue

                    if file_metadata and file_metadata.get("trashed"):
                        await self._delete_gone_item(file_metadata.get("id"))
                        continue

                    if file_metadata:
                        item_drive_id = file_metadata.get("driveId")
                        if item_drive_id:
                            # Membership means sync_shared_drives already walks this drive  
                            # for this user. Everything else arrived through an individual
                            # grant - including the descendants of a shared folder, which
                            # carry no sharedWithMeTime of their own, so that field cannot
                            # be used to filter here.
                            if item_drive_id in member_drive_ids:
                                continue
                            target = shared_with_me_files
                        else:
                            target = files

                        scoped = await self._apply_folder_scope_to_change(
                            file_metadata,
                            tracked_folder_ids,
                            changes_ids,
                            user_drive_data_source,
                        )
                        target.extend(scoped)
                        if scoped and not item_drive_id:
                            target.extend(await self._my_drive_subtree_to_refresh(
                                file_metadata, user, changes_ids, user_drive_data_source, tracked_folder_ids,
                            ))

                # Process files using common helper method (only if there are files)
                if files:
                    batch_records, batch_count, total_changes = await self._process_drive_files_batch(
                        files=files,
                        user_id=user_permission_id,
                        user_email=user.email,
                        drive_id=drive_id,
                        is_shared_drive=False,
                        context_name=f"user {user.email}",
                        batch_records=batch_records,
                        batch_count=batch_count,
                        total_counter=total_changes,
                        drive_data_source=user_drive_data_source,
                        tracked_folder_ids=tracked_folder_ids
                    )

                if shared_with_me_files:
                    batch_records, batch_count, total_changes = await self._process_shared_with_me_items(
                        items=shared_with_me_files,
                        user=user,
                        user_permission_id=user_permission_id,
                        personal_drive_id=drive_id,
                        context_name=f"shared with me for user {user.email}",
                        batch_records=batch_records,
                        batch_count=batch_count,
                        total_counter=total_changes,
                        drive_data_source=user_drive_data_source,
                        tracked_folder_ids=tracked_folder_ids,
                    )

                # Get next page token
                next_page_token = changes_response.get("nextPageToken")
                new_start_page_token = changes_response.get("newStartPageToken")

                if next_page_token:
                    # More pages to fetch
                    current_page_token = next_page_token
                    self.logger.info(f"📄 More pages available, continuing with token: {current_page_token[:20]}...")
                elif new_start_page_token:
                    # Sync complete, save the new start token for next sync
                    current_page_token = new_start_page_token
                    self.logger.info(f"✅ Sync complete, new start token: {current_page_token[:20]}...")
                    break
                else:
                    self.logger.warning("⚠️ No nextPageToken or newStartPageToken found")
                    break

            # Process remaining records
            batch_records, batch_count = await self._process_remaining_batch_records(
                batch_records, f"user {user.email}"
            )
            # The whole feed is read first, so removed changes refused alike use their runs together.
            if removal_retry_error is not None:
                raise removal_retry_error

            reseeded: dict[str, object] = {}
            failures_before_reseed = self._sync_ledger.item_failures
            if sync_point.get(RESEED_SHARED_WITH_ME):
                shared_failed = self._track_failed_items()
                retry = [str(i) for i in sync_point.get(FAILED_ITEMS) or []]
                holds = SharedFolderWalkHolds(sync_point)
                walk = DrivePageWalk()
                try:
                    if retry:
                        items = [
                            m for m in await self._fetch_failed_items(retry, user_drive_data_source)
                            if m.get("driveId") and m["driveId"] not in (member_drive_ids or set())
                        ]
                        batch_records, _, _ = await self._process_shared_with_me_items(
                            items=items,
                            user=user,
                            user_permission_id=user_permission_id,
                            personal_drive_id=drive_id,
                            context_name=f"shared with me for user {user.email}",
                            batch_records=[],
                            batch_count=0,
                            total_counter=0,
                            drive_data_source=user_drive_data_source,
                            tracked_folder_ids=tracked_folder_ids,
                        )
                        await self._process_remaining_batch_records(batch_records, f"user {user.email}")
                    else:
                        await self.sync_shared_with_me(
                            user=user,
                            user_drive_data_source=user_drive_data_source,
                            user_permission_id=user_permission_id,
                            drive_id=drive_id,
                            tracked_folder_ids=tracked_folder_ids,
                            member_drive_ids=member_drive_ids,
                            holds=holds,
                            walk=walk,
                        )
                except Exception:
                    if holds.changes():
                        await self.drive_delta_sync_point.update_sync_point(sync_point_key, holds.changes())
                    raise
                # A partial listing keeps the mark and is read again in full; items that failed are kept to retry.
                if walk.incomplete:
                    reseeded = holds.changes()
                else:
                    reseeded = {**({} if retry else holds.checkpoint_changes()), **self._reseed_fields(shared_failed, asked=True)}

            # The re-read's failures are carried by their ids, not by holding the feed: a hold would read the feed
            # again on every run one of them keeps failing.
            reseed_failures = self._sync_ledger.item_failures - failures_before_reseed
            if self._sync_ledger.item_failures - reseed_failures - retry_failures > failures_before:
                hold = hold_again(sync_point)
                if hold is not None:
                    await self.drive_delta_sync_point.update_sync_point(sync_point_key, {**hold, **reseeded})
                    self.logger.warning(
                        f"Some changes for {user.email} could not be stored; they are read again next run"
                    )
                    return
                self.logger.error(
                    f"Some changes for {user.email} failed on {MAX_HELD_RUNS} runs in a row; moving on. They are "
                    "read again by id on later runs."
                )
            # Past the cap they wait on the user's queue: the feed moves on, never read again in full for them.
            carried, rest = await self._failed_ids_to_carry(user, feed_failed, relisted=False)
            if carried or feed_retry:
                reseeded = {**reseeded, FEED_FAILED_ITEMS: carried}

            # Update sync point with latest page token
            if current_page_token and current_page_token != page_token:
                self.logger.info(f"💾 Updating sync point from {page_token[:20]}... to {current_page_token[:20]}...")
                checkpoint: dict[str, object] = {"pageToken": current_page_token, **reseeded, **released(sync_point)}
                # Counts at the limit were kept until now, so a replay gave up again at once.
                if held_removals.folder_ids():
                    checkpoint[HELD_REMOVED_CHANGES] = []
                await self.drive_delta_sync_point.update_sync_point(sync_point_key, checkpoint)
                self.logger.info(f"✅ Incremental sync completed for user {user.email}. Processed {total_changes} changes.")
            elif reseeded:
                await self.drive_delta_sync_point.update_sync_point(sync_point_key, reseeded)
            else:
                self.logger.info("Sync point not updated (token unchanged)")
            await self._trim_feed_queue(user, rest)

    async def _process_shared_with_me_items(
        self,
        items: List[dict],
        user: AppUser,
        user_permission_id: str,
        personal_drive_id: str,
        context_name: str,
        batch_records: List,
        batch_count: int,
        total_counter: int,
        drive_data_source: GoogleDriveDataSource,
        tracked_folder_ids: Optional[set] = None,
    ) -> Tuple[List, int, int]:
        """
        Process shared-with-me items, grouped by the record group they belong to.

        An item in a drive this run enumerates keeps that drive as its record group, so an
        individual grant does not detach it from where sync_shared_drives filed it - it
        just gains the grantee's 0S: group as well. An item in a drive nobody enumerates
        has no record group to attach to and syncs standalone.
        """
        groups: Dict[Tuple[bool, str], List[dict]] = {}
        for item in items:
            item_drive_id = item.get("driveId")
            if item_drive_id and item_drive_id in self._synced_drive_ids:
                key = (True, item_drive_id)
            else:
                key = (False, personal_drive_id)
            groups.setdefault(key, []).append(item)

        for (is_shared_drive, group_drive_id), group_items in groups.items():
            batch_records, batch_count, total_counter = await self._process_drive_files_batch(
                files=group_items,
                user_id=user_permission_id,
                user_email=user.email,
                drive_id=group_drive_id,
                is_shared_drive=is_shared_drive,
                context_name=context_name,
                batch_records=batch_records,
                batch_count=batch_count,
                total_counter=total_counter,
                drive_data_source=drive_data_source,
                tracked_folder_ids=tracked_folder_ids,
                force_shared_with_me=True
            )

        return batch_records, batch_count, total_counter

    async def _expand_shared_folders(
        self,
        items: List[dict],
        seen_ids: set,
        drive_data_source: GoogleDriveDataSource,
        *,
        holds: SharedFolderWalkHolds | None = None,
        walk: DrivePageWalk | None = None,
    ) -> List[dict]:
        """
        Walk the subtree under every folder in `items`, returning the descendants.

        Drive sets sharedWithMeTime only on the item actually shared, and its `q` has no
        recursive parent operator, so a shared folder arrives with none of its contents.
        `seen_ids` is mutated as descendants are found, so overlapping shares and items
        already in flight are processed once. `holds` counts the runs a folder's walk has
        failed on an unrecognised 403, so one such folder is skipped after
        MAX_UNRECOGNISED_403_RUNS instead of failing every full sync; without it every
        such failure is raised.
        """
        folder_mime = MimeTypes.GOOGLE_DRIVE_FOLDER.value
        provider = static_data_source_provider(drive_data_source)
        descendants: List[dict] = []

        for item in items:
            folder_id = item.get("id")
            if not folder_id or item.get("mimeType") != folder_mime:
                continue

            self.logger.info(f"Shared folder {item.get('name')}; fetching descendants")

            # drive_scoped=False keeps the walk on the user corpus: corpora=drive needs
            # membership of the shared drive, which is exactly what this path lacks.
            found: List[dict] = []
            try:
                async for child_batch in fetch_folder_children(
                    folder_id,
                    seen_ids,
                    provider,
                    fields=DRIVE_WORKSPACE_SYNC_FILES_LIST_FIELDS,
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
                        f"Shared folder {folder_id} no longer accessible (HTTP {e.resp.status}); skipping"
                    )
                    continue
                if holds is not None and is_unrecognised_403(e):
                    if holds.give_up(folder_id, e):
                        self.logger.error(
                            f"Skipping the contents of shared folder {folder_id}: Google Drive has "
                            "refused to list them with no reason this connector recognises (HTTP 403) on "
                            f"{MAX_UNRECOGNISED_403_RUNS} runs in a row. The folder itself is synced "
                            "and the rest of this user's sync goes on. Check that the folder is still "
                            "shared with this user, then run a full sync of this connector to bring "
                            "its files in."
                        )
                        continue
                    self.logger.warning(
                        f"Could not list shared folder {folder_id}: Google Drive refused with no "
                        "reason this connector recognises (HTTP 403). The rest of the walk goes on, "
                        "but this user's sync stops before saving its checkpoint, so the folder is "
                        f"read again next run (attempt {holds.runs.runs(folder_id)} of "
                        f"{MAX_UNRECOGNISED_403_RUNS})."
                    )
                    continue
                # Anything else (rate limiting -- including a 403 with a
                # rateLimitExceeded/userRateLimitExceeded reason -- transient 5xx,
                # etc.) must not be swallowed: the sync-point save below would then
                # permanently skip this folder's descendants since incremental sync
                # never replays them.
                self.logger.error(
                    f"Failed to list children of shared folder {folder_id}: {e}"
                )
                raise
            except Exception as e:
                self.logger.error(
                    f"Failed to list children of shared folder {folder_id}: {e}"
                )
                raise

            if holds is not None:
                holds.walked(folder_id)
            seen_ids.update(child_id for child in found if (child_id := child.get("id")))
            descendants.extend(found)

        return descendants

    async def sync_shared_with_me(
        self,
        user: AppUser,
        user_drive_data_source: GoogleDriveDataSource,
        user_permission_id: str,
        drive_id: str,
        tracked_folder_ids: Optional[set] = None,
        member_drive_ids: Optional[set] = None,
        holds: SharedFolderWalkHolds | None = None,
        walk: DrivePageWalk | None = None,
    ) -> None:
        """
        Seed items that live in a shared drive and were shared individually with this user.

        Neither existing path reaches them: the personal-drive listing runs with Drive's
        defaults, which drop every shared drive item regardless of how access was granted,
        and sync_shared_drives only covers drives the user is a member of. A file shared out
        of a shared drive this connector never enumerates - typically one in another
        Workspace tenant - arrives through neither.

        Full sync only. changes_list carries the deltas afterwards, so this does not repeat
        on every run; each item costs a permissions_list call.

        Args:
            user: AppUser object containing email, source_user_id, etc.
            user_drive_data_source: GoogleDriveDataSource instance for the user
            user_permission_id: User's permission ID from Google Drive
            drive_id: The user's personal drive ID
            tracked_folder_ids: Folder scope for this run, or None to sync everything
            member_drive_ids: Shared drives this user belongs to, which sync_shared_drives
                covers for them
            holds: Runs each shared folder's walk has failed on an unrecognised 403
            walk: Marked incomplete when Drive could not list every shared item
        """
        member_drive_ids = member_drive_ids or set()
        if walk is None:
            walk = DrivePageWalk()
        seen_page_tokens: set[str] = set()
        self.logger.info(f"Syncing shared with me items for user {user.email}")

        context_name = f"shared with me for user {user.email}"
        batch_records: List = []
        batch_count = 0
        total_files = 0
        current_page_token: Optional[str] = None
        # Persists across pages so a subtree already pulled in behind one shared folder
        # is not re-walked when an overlapping/nested share surfaces on a later page.
        seen_ids: set = set()

        while True:
            list_params = {
                "q": "sharedWithMe = true and trashed = false",
                "supportsAllDrives": True,
                "includeItemsFromAllDrives": True,
                "fields": DRIVE_WORKSPACE_SYNC_FILES_LIST_FIELDS,
            }

            if current_page_token:
                if current_page_token in seen_page_tokens:
                    walk.incomplete = True
                    raise GoogleDriveError(
                        "Google Drive repeated a page token while listing shared-with-me files"
                    )
                seen_page_tokens.add(current_page_token)
                list_params["pageToken"] = current_page_token

            self.logger.info(
                f"📥 Fetching shared with me page for {user.email} "
                f"(token: {current_page_token[:20] if current_page_token else 'initial'}...)"
            )
            files_response = await user_drive_data_source.files_list(**list_params)
            if not isinstance(files_response, dict):
                walk.incomplete = True
                break
            if files_response.get("incompleteSearch") is True:
                self.logger.warning(
                    "Google Drive reported incompleteSearch while listing files shared with %s",
                    user.email,
                )
                walk.incomplete = True

            # No driveId means a personal-drive share, already returned by the caller's
            # own listing. A drive this user belongs to is walked by sync_shared_drives.
            # Already-seen ids are dropped too, in case an earlier page's folder
            # expansion already pulled this item in.
            files = [
                file_metadata
                for file_metadata in files_response.get("files", [])
                if file_metadata.get("driveId")
                and file_metadata["driveId"] not in member_drive_ids
                and file_metadata.get("id") not in seen_ids
            ]

            # A shared folder arrives without its contents; pull its subtree in behind it.
            seen_ids.update(file_id for f in files if (file_id := f.get("id")))
            files.extend(
                await self._expand_shared_folders(
                    files, seen_ids, user_drive_data_source, holds=holds, walk=walk
                )
            )

            if files:
                batch_records, batch_count, total_files = await self._process_shared_with_me_items(
                    items=files,
                    user=user,
                    user_permission_id=user_permission_id,
                    personal_drive_id=drive_id,
                    context_name=context_name,
                    batch_records=batch_records,
                    batch_count=batch_count,
                    total_counter=total_files,
                    drive_data_source=user_drive_data_source,
                    tracked_folder_ids=tracked_folder_ids,
                )

            # Paging is driven by the token alone: an empty page here only means everything
            # on it was filtered out, not that the listing is exhausted.
            current_page_token = files_response.get("nextPageToken")
            if not current_page_token:
                break

        await self._process_remaining_batch_records(batch_records, context_name)

        if holds is not None:
            holds.raise_if_retrying()
        if walk.incomplete:
            self._sync_ledger.note_incomplete()

        self.logger.info(
            f"✅ Synced {total_files} shared with me item(s) for user {user.email}"
        )

    async def _note_foreign_drives_reached(self, user: AppUser, listed: list[dict]) -> None:
        """Record which foreign shared drives this user reaches, from their complete drive listing.

        The admin listing cannot see another organization's drive, so its record group never gets members, and the
        files a member who reads sharing writes, whose member access comes from that group, reach nobody. Each user
        who lists such a drive is a member of its group, and one who no longer lists it is removed. A file only
        Viewers wrote is reached through each opener's own grant. A drive with no members left keeps its
        records, with its group's grants revoked: deleting them would also take files someone still reaches
        through a share of their own, and their change feed would never report those files again.
        """
        try:
            await self._load_listed_shared_drives()
        except _ItemReadFailed as e:
            self.logger.warning(f"Foreign shared drives not updated for user {user.source_user_id}: {e}")
            return
        email = (user.email or "").lower()
        if not email:
            return
        reached: dict[str, str] = {}
        for drive in listed:
            drive_id = drive.get("id")
            if drive_id and self._pass_drive_ids_filter(drive_id) and await self._is_foreign_drive(drive_id):
                reached[drive_id] = drive.get("name") or drive_id
        await self._reconcile_foreign_drives(email, reached, user.source_user_id)

    async def _is_foreign_drive(self, drive_id: str) -> bool:
        """Whether a drive is another organization's: missing from the admin listing, and confirmed by the admin's
        drives.get (404). A drive the admin can still open was left out of a short listing; one whose answer is not
        known is left alone this run. Neither is written, or its own grants would be replaced."""
        if drive_id in self._listed_shared_drive_ids:
            return False
        return await self._admin_sees_drive(drive_id) is False

    async def _admin_sees_drive(self, drive_id: str) -> bool | None:
        """The admin's drives.get answer for a drive missing from its listing, once a run."""
        if drive_id not in self._foreign_drive_confirmed:
            answer = await self._shared_drive_exists(drive_id)
            if answer is True:
                # The admin flag opens the domain's drives; it does not refuse an admin who is a member of another
                # organization's drive, so a 200 alone does not make the drive this domain's. Unlike a deletion,
                # taking it for another organization's on a listing that left it out costs no access it holds.
                answer = await self._domain_lists_drive(drive_id, self._admin_drive_names.get(drive_id, ""))
            self._foreign_drive_confirmed[drive_id] = answer
        return self._foreign_drive_confirmed[drive_id]

    async def _read_drive_from_the_start(self, source_user_id: str, drive_id: str) -> None:
        """Forget how far this user read the drive's changes, so their next pass lists all of it."""
        await self.drive_delta_sync_point.delete_sync_point(
            generate_record_sync_point_key(RecordType.DRIVE.value, "drives", f"{source_user_id}_{drive_id}")
        )

    async def _active_member_emails(self) -> set[str]:
        """The active users this deployment syncs, read afresh; a failed read raises rather than answer nobody."""
        users = await self._get_users_to_sync(self.synced_users, raise_on_error=True)
        return {u.email.lower() for u in users if u.is_active and u.email}

    async def _note_foreign_folder_limited(self, drive_id: str, folder_id: str, *, limited: bool) -> bool:
        """Keep the stored set of foreign folders known to be limited; True when this one has just turned limited,
        in which case its check is stored as pending too. A failed read or write raises."""
        item = [drive_id, folder_id]
        async with self._foreign_limited_lock:
            stored = await self.drive_delta_sync_point.read_sync_point(FOREIGN_LIMITED_SUBTREES_SYNC_POINT_KEY) or {}
            known = json.loads(stored.get("known") or "[]")
            pending = json.loads(stored.get("folders") or "[]")
            reopened = json.loads(stored.get("reopened") or "[]")
            if limited == (item in known):
                return False
            if limited:
                known.append(item)
                if item not in pending:
                    pending.append(item)
            else:
                known.remove(item)
                # Its members lost their own grants below it, and no feed reports those files again.
                if drive_id not in reopened:
                    reopened.append(drive_id)
            await self.drive_delta_sync_point.update_sync_point(
                FOREIGN_LIMITED_SUBTREES_SYNC_POINT_KEY,
                {"known": json.dumps(sorted(known)), "folders": json.dumps(sorted(pending)),
                 "reopened": json.dumps(sorted(reopened))},
            )
            return limited

    async def _read_reopened_drives_again(self) -> None:
        """Once a run, after every user's pass: the members of a foreign drive one of whose limited folders was opened
        again read it from the start next run, which gives back their own grants below it. A drive with a member a
        cut user listing left out stays listed for the next run."""
        async with self._foreign_limited_lock:
            stored = await self.drive_delta_sync_point.read_sync_point(FOREIGN_LIMITED_SUBTREES_SYNC_POINT_KEY) or {}
            reopened = json.loads(stored.get("reopened") or "[]")
            if not reopened:
                return
            drives = json.loads(
                (await self.drive_delta_sync_point.read_sync_point(FOREIGN_SHARED_DRIVES_SYNC_POINT_KEY) or {}).get("drives")
                or "{}"
            )
            users = {(u.email or "").lower(): u.source_user_id for u in self.synced_users if u.email}
            left = []
            for drive_id in reopened:
                for email in (drives.get(drive_id) or {}).get("members") or []:
                    if email in users:
                        await self._read_drive_from_the_start(users[email], drive_id)
                    elif self._listing_cut and drive_id not in left:
                        left.append(drive_id)
            await self.drive_delta_sync_point.update_sync_point(
                FOREIGN_LIMITED_SUBTREES_SYNC_POINT_KEY, {"reopened": json.dumps(left)}
            )

    async def _check_foreign_limited_subtrees(self) -> None:
        """Once a run, after every write: for each foreign drive's folder that turned limited (this run's, and any a
        failed check left), remove a member's own grant on it or below it when Google, asked as them, says they no
        longer open that file. A share of their own keeps it. A check that fails is kept and tried again next run."""
        async with self._foreign_limited_lock:
            stored = await self.drive_delta_sync_point.read_sync_point(FOREIGN_LIMITED_SUBTREES_SYNC_POINT_KEY) or {}
            raw = stored.get("folders") or "[]"
            pending = {tuple(f) for f in (json.loads(raw) if isinstance(raw, str) else [])} | self._foreign_limited_folders
            if not pending:
                return
            drives_raw = (await self.drive_delta_sync_point.read_sync_point(FOREIGN_SHARED_DRIVES_SYNC_POINT_KEY) or {})
            drives = json.loads(drives_raw.get("drives") or "{}") if isinstance(drives_raw.get("drives") or "{}", str) else {}
            users = {(u.email or "").lower(): u for u in self.synced_users if u.is_active and u.email}
            left: set[tuple[str, str]] = set()
            for drive_id, folder_id in sorted(pending):
                try:
                    if drive_id not in drives:
                        # No membership stored (the admin's drives.get gave no answer): unknown, not empty. One the
                        # admin does see is no foreign drive, and the admin path writes its grants.
                        if drive_id not in self._listed_shared_drive_ids and await self._admin_sees_drive(drive_id) is not True:
                            left.add((drive_id, folder_id))
                        continue
                    members = set(drives[drive_id].get("members") or [])
                    if not await self._check_limited_subtree(folder_id, members, users):
                        left.add((drive_id, folder_id))
                except Exception as e:
                    left.add((drive_id, folder_id))
                    self._sync_ledger.note_incomplete()
                    self.logger.error(f"Foreign shared drive {drive_id}: a limited folder's grants not checked: {e}",
                                      exc_info=True)
            self._foreign_limited_folders = set()
            await self.drive_delta_sync_point.update_sync_point(
                FOREIGN_LIMITED_SUBTREES_SYNC_POINT_KEY,
                {"known": stored.get("known") or "[]", "folders": json.dumps(sorted(list(f) for f in left))},
            )

    async def _check_limited_subtree(self, folder_id: str, members: set[str], users: dict[str, AppUser]) -> bool:
        """Check each member's own grant on the folder and below it. Whether every grant was settled: a probe that
        fails, or a member a cut user listing left out, leaves the folder to the next run while the others are still
        checked. A member a complete listing does not have is no longer synced; the prune removes them."""
        processor = self.data_entities_processor
        settled = True
        sources: dict[str, GoogleDriveDataSource] = {}
        root = await processor.get_record_by_external_id(connector_id=self.connector_id, external_record_id=folder_id)
        pending, seen = ([root] if root is not None else []), set()
        while pending:
            record = pending.pop()
            if record.id in seen:
                continue
            seen.add(record.id)
            held = (await processor.get_roles_on_record(record.id))[0]
            for email in sorted(e for e in held if e in members):
                if email not in users:
                    settled = settled and not self._listing_cut
                    continue
                try:
                    opens = await self._leaver_still_opens(record, users[email], sources)
                except Exception as e:
                    settled = False
                    self._sync_ledger.note_incomplete()
                    self.logger.warning(f"A limited folder's grant on record {record.id} not checked: {e}")
                    continue
                if opens:
                    continue
                try:
                    await processor.delete_permission_from_record(record.id, email, self.connector_id)
                except Exception as e:
                    settled = False
                    self._sync_ledger.note_incomplete()
                    self.logger.warning(f"A limited folder's grant on record {record.id} not removed: {e}")
            if record.mime_type in FOLDER_MIME_TYPES:
                # Trashed ones too: restored, they would come back still granting a member it cuts out.
                pending.extend(await processor.get_records_by_parent(
                    self.connector_id, record.external_record_id, visibility=RecordVisibility.ALL
                ))
        return settled

    async def _prune_foreign_drives(self) -> None:
        """Once a run, after the users' syncs: drop the members who are no longer users this deployment syncs.

        Each user's sync only removes that user. Someone who stops being synced never lists the drive again, and
        when nobody is synced no user's sync runs at all, so their grants would stay.
        """
        if self._listing_cut:
            return
        try:
            await self._load_listed_shared_drives()
        except _ItemReadFailed as e:
            self.logger.warning(f"Foreign shared drive members not pruned: {e}")
            return
        await self._reconcile_foreign_drives(None, {})

    async def _reconcile_foreign_drives(
        self, email: str | None, reached: dict[str, str], source_user_id: str | None = None
    ) -> None:
        """Make ``email`` a member of the ``reached`` foreign drives and of no other, keep only members this
        deployment syncs, and write each drive whose membership changed."""
        # A cut user listing leaves people out who are still there, so nobody is pruned on it but those known to be
        # suspended or archived. A failed read of who is active raises: it is not "nobody".
        active = None if self._listing_cut else await self._active_member_emails()
        async with self._foreign_drives_lock:
            stored = await self.drive_delta_sync_point.read_sync_point(FOREIGN_SHARED_DRIVES_SYNC_POINT_KEY) or {}
            # Kept as one JSON string: a sync point on Neo4j cannot hold a nested map.
            raw = stored.get("drives")
            # Nothing stored: the first run that stores memberships, or the first since a full sync deleted the
            # connector's sync points. Who was a member, and who may have left since, is taken from the graph.
            known = json.loads(raw) if isinstance(raw, str) else await self._foreign_drives_in_graph()
            drives = {
                drive_id: {
                    "name": entry.get("name") or drive_id,
                    "members": list(entry.get("members") or []),
                    # Revoked from the group, with grants of their own on the drive's files still to remove.
                    "leavers": list(entry.get("leavers") or []),
                    # How far each leaver's cleanup got, when it failed partway.
                    **({"cursors": dict(entry["cursors"])} if entry.get("cursors") else {}),
                    # Taken from the graph, with the holders of grants on its files still to compare (the prune).
                    **({"unchecked": True} if entry.get("unchecked") else {}),
                }
                for drive_id, entry in known.items()
                # A drive the admin listing now has is synced, and its grants written, by the admin path.
                if drive_id not in self._listed_shared_drive_ids
            }
            # A stored drive is checked again as the one just listed are: one the admin can open was left out of a
            # short listing and is dropped without a write, so it keeps its own grants; one whose answer is not
            # known is left as stored this run.
            dropped: set[str] = set()
            unknown: set[str] = set()
            for drive_id in [d for d in drives if d not in reached]:
                seen_by_admin = await self._admin_sees_drive(drive_id)
                if seen_by_admin is True:
                    del drives[drive_id]
                    dropped.add(drive_id)
                elif seen_by_admin is None:
                    unknown.add(drive_id)
            for drive_id, name in reached.items():
                if drive_id not in drives:
                    drives[drive_id] = await self._foreign_drive_in_graph(drive_id, name)
            before = {drive_id: set(entry["members"]) for drive_id, entry in drives.items()}
            # A drive is written once a run, as the admin path writes every listed drive, so a full sync in progress
            # sees its group and grants; after that only when its membership changes.
            to_write = (set(reached) | set(drives)) - self._foreign_drives_written - unknown
            for drive_id, name in reached.items():
                entry = drives[drive_id]
                # Back in the drive: a later leave starts its cleanup from the first page, not where an earlier one
                # stopped, since their syncs since may have written grants before it.
                if email in entry.get("cursors", {}):
                    entry["cursors"].pop(email)
                    to_write.add(drive_id)
                    if not entry["cursors"]:
                        entry.pop("cursors")
                if email not in entry["members"] and source_user_id:
                    # They join, perhaps again: a change feed from before they left has none of the files they hold
                    # no grant on, so they read the drive from the start. Before the membership is stored, or a
                    # failure here would leave a member who never reads it.
                    await self._read_drive_from_the_start(source_user_id, drive_id)
                if email not in entry["members"] or entry["name"] != name:
                    to_write.add(drive_id)
                entry["members"] = sorted({*entry["members"], email})
                entry["name"] = name
            for drive_id, entry in drives.items():
                if drive_id in unknown:
                    continue
                kept = [
                    m for m in entry["members"]
                    if (m != email or drive_id in reached)
                    and (m in active if active is not None else not self._is_inactive_email(m))
                ]
                if kept != entry["members"]:
                    entry["members"] = kept
                    to_write.add(drive_id)
            # The membership meant for each drive, a leaver's revocation included, is stored before any group write:
            # a write that fails is retried by the next run's write, and no later rewrite can start from a membership
            # that still holds someone revoked.
            if email is None and active is not None:
                # Every user's pass is done, so the members are known: anyone else who holds a grant on the files of a
                # drive taken from the graph is checked as a leaver is. Google decides what each of them keeps.
                for drive_id, entry in drives.items():
                    if drive_id in unknown or not entry.get("unchecked"):
                        continue
                    try:
                        holders = await self._foreign_drive_grant_holders(drive_id)
                    except Exception as e:
                        self._sync_ledger.note_incomplete()
                        self.logger.error(f"Foreign shared drive {drive_id}: grant holders not read: {e}", exc_info=True)
                        continue
                    entry.pop("unchecked")
                    synced_or_inactive = {h for h in holders if h in active or self._is_inactive_email(h)}
                    entry["leavers"] = sorted((set(entry["leavers"]) | synced_or_inactive) - set(entry["members"]))
            for drive_id in to_write:
                entry = drives[drive_id]
                gone = before.get(drive_id, set()) - set(entry["members"])
                entry["leavers"] = sorted((set(entry["leavers"]) | gone) - set(entry["members"]))
            await self._save_foreign_drives(raw, known, drives, dropped, unknown)
            for drive_id in sorted(to_write):
                entry = drives[drive_id]
                try:
                    await self._write_foreign_drive(drive_id, entry)
                except Exception as e:
                    # Not written now, whatever an earlier write this run did: no leaver's grants go, and the next
                    # reconcile writes it again.
                    self._foreign_drives_written.discard(drive_id)
                    self._sync_ledger.note_incomplete()
                    self.logger.error(f"Foreign shared drive {drive_id} not updated: {e}", exc_info=True)
                    continue
                self._foreign_drives_written.add(drive_id)
            # A leaver's own grants on the drive's files go once the revocation is written (this run), and are
            # retried each run until they are; a drive whose standing is unknown this run is left as stored.
            changed = False
            for drive_id, entry in drives.items():
                if drive_id in unknown or not entry["leavers"] or drive_id not in self._foreign_drives_written:
                    continue
                cleared = []
                for leaver in entry["leavers"]:
                    if (drive_id, leaver) in self._leaver_cleanup_failed:
                        continue
                    cursors = entry.setdefault("cursors", {})
                    try:
                        await self._drop_leaver_grants(drive_id, leaver, cursors)
                    except Exception as e:
                        self._leaver_cleanup_failed.add((drive_id, leaver))
                        changed = True  # keep how far it got
                        self._sync_ledger.note_incomplete()
                        self.logger.error(f"Foreign shared drive {drive_id}: a leaver's grants not removed: {e}",
                                          exc_info=True)
                        continue
                    cleared.append(leaver)
                if cleared:
                    entry["leavers"] = [m for m in entry["leavers"] if m not in cleared]
                    changed = True
                if not entry.get("cursors"):
                    entry.pop("cursors", None)
            if changed:
                await self._save_foreign_drives(raw, known, drives, dropped, unknown)

    async def _foreign_drive_in_graph(self, drive_id: str, name: str) -> dict:
        """What the graph says of a drive whose membership is not stored: the users its group grants. A drive not in
        the graph yet has nobody, and no grants to check."""
        group = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, drive_id)
        if group is None or not getattr(group, "id", None):
            return {"name": name, "members": [], "leavers": []}
        members = await self.data_entities_processor.get_users_on_record_group(group.id)
        return {"name": name, "members": sorted(members), "leavers": [], "unchecked": True}

    async def _foreign_drives_in_graph(self) -> dict[str, dict]:
        """The drives written as another organization's that the admin listing does not have, as the graph has them.

        So is a group with no description: an earlier version stored only a stub of a foreign drive, as its files named
        it. Whose drive each is gets asked of the admin (`_reconcile_foreign_drives`) before anything is written.
        """
        groups = await self.data_entities_processor.get_record_groups_of_type(self.connector_id, RecordGroupType.DRIVE)
        found = {
            g["externalGroupId"]: g.get("groupName") or g["externalGroupId"] for g in groups
            if g.get("externalGroupId") and g.get("description") in (FOREIGN_SHARED_DRIVE_DESCRIPTION, None, "")
            and g["externalGroupId"] not in self._listed_shared_drive_ids
        }
        return {drive_id: await self._foreign_drive_in_graph(drive_id, name) for drive_id, name in found.items()}

    async def _tracked_foreign_drive_ids(self) -> set[str]:
        """The other organizations' drives this deployment tracks: stored, or written as one. A failed read raises."""
        stored = await self.drive_delta_sync_point.read_sync_point(FOREIGN_SHARED_DRIVES_SYNC_POINT_KEY) or {}
        raw = stored.get("drives")
        tracked = set(json.loads(raw)) if isinstance(raw, str) else set()
        groups = await self.data_entities_processor.get_record_groups_of_type(self.connector_id, RecordGroupType.DRIVE)
        return tracked | {
            g["externalGroupId"] for g in groups
            if g.get("externalGroupId") and g.get("description") == FOREIGN_SHARED_DRIVE_DESCRIPTION
        }

    async def _foreign_drive_grant_holders(self, drive_id: str) -> set[str]:
        """Everyone who holds a grant of their own on a file of the drive."""
        processor = self.data_entities_processor
        group = await processor.get_record_group_by_external_id(self.connector_id, drive_id)
        if group is None or not getattr(group, "id", None):
            return set()
        holders: set[str] = set()
        after_key: str | None = None
        while True:
            page = await processor.get_records_by_status(
                self.connector_id, None, limit=FOREIGN_DRIVE_PAGE_SIZE, record_group_id=group.id, after_key=after_key,
                visibility=RecordVisibility.ALL,
            )
            if not isinstance(page, list):
                raise RuntimeError(f"The records of shared drive {drive_id} could not be listed")
            for record in page:
                holders.update((await processor.get_roles_on_record(record.id))[0])
            if len(page) < FOREIGN_DRIVE_PAGE_SIZE:
                return holders
            after_key = getattr(page[-1], "id", None)
            if not after_key:
                raise RuntimeError(f"The records of shared drive {drive_id} could not be paged")

    async def _save_foreign_drives(
        self, raw: str | None, known: dict, drives: dict, dropped: set[str], unknown: set[str]
    ) -> None:
        """Store the foreign drives' memberships: each drive as meant now, one whose standing is unknown as stored."""
        saved = {
            drive_id: {k: v for k, v in entry.items() if k != "leavers" or v}
            for drive_id, entry in {**known, **{d: e for d, e in drives.items() if d not in unknown}}.items()
            if drive_id not in self._listed_shared_drive_ids and drive_id not in dropped
        }
        if saved != known or not isinstance(raw, str):
            await self.drive_delta_sync_point.update_sync_point(
                FOREIGN_SHARED_DRIVES_SYNC_POINT_KEY, {"drives": json.dumps(saved, sort_keys=True)}
            )

    async def _drop_leaver_grants(self, drive_id: str, email: str, cursors: dict[str, str] | None = None) -> None:
        """Remove a leaver's own grants from a foreign drive's files.

        A member who cannot read a file's sharing holds a read grant of their own on it, and a leaver's sync never
        opens the drive again to remove it. Each is removed only when Google, asked as them, says they no longer
        open the file; a file in their "Shared with Me" was shared with them on the file itself and stays.
        """
        processor = self.data_entities_processor
        group = await processor.get_record_group_by_external_id(self.connector_id, drive_id)
        if group is None or not getattr(group, "id", None):
            return
        shared_with_me = await processor.get_record_group_by_external_id(self.connector_id, f"0S:{email}")
        # A leaver still synced is asked whether they open each file: a share of their own on it (below a limited
        # folder, say) keeps their grant. One no longer synced cannot be asked, and reads nothing here any more.
        leaver = next((u for u in self.synced_users if u.is_active and (u.email or "").lower() == email), None)
        if leaver is None and getattr(self, "_listing_cut", False) and not self._is_inactive_email(email):
            # Left out of a cut user listing is not known to be no longer synced: the cleanup waits for a whole one.
            raise RuntimeError(f"A leaver of shared drive {drive_id} is missing from a cut user listing")
        sources: dict[str, GoogleDriveDataSource] = {}
        # A cleanup that failed partway resumes after the last page it finished (``cursors``, stored with the drive).
        cursors = {} if cursors is None else cursors
        after_key: str | None = cursors.get(email)
        # A file whose check fails does not hold back the rest: they are all checked, and the cursor stays before the
        # first page with a failure, so the next run checks that file again.
        failure: Exception | None = None
        while True:
            # Trashed ones too: restored, they would come back still granting the leaver.
            page = await processor.get_records_by_status(
                self.connector_id, None, limit=FOREIGN_DRIVE_PAGE_SIZE, record_group_id=group.id, after_key=after_key,
                visibility=RecordVisibility.ALL,
            )
            if not isinstance(page, list):
                raise RuntimeError(f"The records of shared drive {drive_id} could not be listed")
            for record in page:
                try:
                    await self._drop_leaver_grant(record, email, leaver, shared_with_me, sources)
                except Exception as e:
                    failure = failure or e
            if len(page) < FOREIGN_DRIVE_PAGE_SIZE:
                if failure is not None:
                    raise RuntimeError(f"A grant of a leaver on shared drive {drive_id} was not checked") from failure
                cursors.pop(email, None)
                return
            after_key = getattr(page[-1], "id", None)
            if not after_key:
                raise RuntimeError(f"The records of shared drive {drive_id} could not be paged")
            if failure is None:
                cursors[email] = after_key

    async def _drop_leaver_grant(
        self, record: Record, email: str, leaver: AppUser | None, shared_with_me: RecordGroup | None,
        sources: dict[str, GoogleDriveDataSource],
    ) -> None:
        """Remove a leaver's own grant from one file of the drive they left, unless Google says they still open it."""
        processor = self.data_entities_processor
        if shared_with_me is not None and await processor.record_in_group(record.id, shared_with_me.id):
            return
        if email not in (await processor.get_roles_on_record(record.id))[0]:
            # No grant of theirs on it: nothing to remove, and nothing to ask Google.
            return
        if leaver is not None and await self._leaver_still_opens(record, leaver, sources):
            return
        await processor.delete_permission_from_record(record.id, email, self.connector_id)

    async def _leaver_still_opens(
        self, record: Record, user: AppUser, sources: dict[str, GoogleDriveDataSource]
    ) -> bool:
        """Whether a leaver still opens the file, asked as them. A limited folder shows its name to people it cuts
        out, with `canListChildren` false: that is not access to what is in it, which inherits their grant. "Not
        found" or a known refusal is not; any other failure raises."""
        source = sources.get(user.email)
        if source is None:
            source = await self._build_user_drive_data_source(user)
            sources[user.email] = source
        try:
            metadata = await source.files_get(
                fileId=record.external_record_id, supportsAllDrives=True,
                fields="id, trashed, mimeType, capabilities/canListChildren",
            )
        except HttpError as e:
            if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                return False
            raise
        if metadata.get("mimeType") == MimeTypes.GOOGLE_DRIVE_FOLDER.value:
            return bool((metadata.get("capabilities") or {}).get("canListChildren"))
        return True

    async def _write_foreign_drive(self, drive_id: str, entry: dict) -> None:
        """Write a foreign drive's group with a READ grant for each member; with none, its grants are revoked."""
        group = RecordGroup(
            name=entry["name"],
            org_id=self.data_entities_processor.org_id,
            external_group_id=drive_id,
            description=FOREIGN_SHARED_DRIVE_DESCRIPTION,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            group_type=RecordGroupType.DRIVE,
        )
        grants = [Permission(email=m, type=PermissionType.READ, entity_type=EntityType.USER) for m in entry["members"]]
        await self.data_entities_processor.on_new_record_groups([(group, grants)])

    async def _list_user_shared_drives(
        self, user_drive_data_source: GoogleDriveDataSource
    ) -> List[Dict]:
        """List every shared drive this user is a member of, before any filtering.

        Lets pagination errors propagate rather than returning a partial list: a
        truncated membership set would make sync_shared_with_me misroute items from
        an unlisted member drive, and sync_shared_drives would silently never sync
        that drive at all. This runs before any writes for the user this cycle, so
        raising here just fails the whole run cleanly for a clean retry next time.
        """
        all_user_drives: List[Dict] = []
        page_token: Optional[str] = None

        while True:
            drives_response = await user_drive_data_source.drives_list(
                pageSize=100,
                pageToken=page_token
            )

            drives_data = drives_response.get("drives", [])

            all_user_drives.extend(drives_data)

            page_token = drives_response.get("nextPageToken")
            if not page_token:
                break

        return all_user_drives

    async def sync_shared_drives(
        self,
        user: AppUser,
        user_drive_data_source: GoogleDriveDataSource,
        user_permission_id: str,
        tracked_folder_ids: Optional[set] = None,
        user_drives: Optional[List[Dict]] = None
    ) -> set:
        """
        Synchronizes shared drives that the user is a member of.
        Handles both full sync and incremental sync for each shared drive.

        Args:
            user: AppUser object containing email, source_user_id, etc.
            user_drive_data_source: GoogleDriveDataSource instance for the user
            user_permission_id: User's permission ID from Google Drive
            tracked_folder_ids: Folder scope for this run, or None to sync everything
            user_drives: Membership listing already fetched by the caller, to avoid a
                second drives_list call

        Returns:
            The ids of the shared drives this user reached, for the placeholder sweep.
        """
        self.logger.info(f"Syncing shared drives for user {user.email}")
        synced_drive_ids: set = set()
        try:
            if user_drives is None:
                user_drives = await self._list_user_shared_drives(user_drive_data_source)

            all_user_drives = [d for d in user_drives if self._pass_drive_ids_filter(d.get("id", ""))]

            if not all_user_drives:
                self.logger.info(f"No shared drives found for user {user.email}")
            else:
                self.logger.info(f"Found {len(all_user_drives)} shared drives for user {user.email}")

                # Process each shared drive
                for drive in all_user_drives:
                    drive_id = drive.get("id")
                    drive_name = drive.get("name", "Unnamed Drive")

                    if not drive_id:
                        self.logger.warning(f"Skipping drive without ID: {drive_name}")
                        continue

                    await self._note_kept_shared_drive(drive_id)
                    try:
                        self.logger.info(f"Syncing shared drive '{drive_name}' (ID: {drive_id}) for user {user.email}")

                        # Generate sync point key for this specific user-drive pair
                        sync_point_key = generate_record_sync_point_key(
                            RecordType.DRIVE.value,
                            "drives",
                            f"{user.source_user_id}_{drive_id}"
                        )

                        # Read sync point to get pageToken (if exists)
                        sync_point = await self.drive_delta_sync_point.read_sync_point(sync_point_key)
                        page_token = sync_point.get("pageToken") if sync_point else None

                        self.logger.info(f"Sync point key: {sync_point_key}")
                        self.logger.info(f"Page token: {page_token[:20] if page_token else 'None'}...")

                        batch_records = []
                        batch_count = 0

                        async def settle_in_drive(
                            file_id: str, _: str | None, drive_id: str = drive_id,
                            source: GoogleDriveDataSource = user_drive_data_source,
                        ) -> _Settled:
                            return await self._apply_shared_drive_removal(
                                file_id, user, drive_id, source, ask_audience=True
                            )

                        await self._recheck_undecided_removals(
                            self._undecided_key(user, drive_id), user, user_drive_data_source, settle_in_drive
                        )
                        drive_failures_before = self._sync_ledger.item_failures
                        drive_failed = self._track_failed_items()

                        # If pageToken doesn't exist (full sync)
                        if not page_token:
                            self._sync_ledger.note_full_listing()
                            self.logger.info(f"🆕 Starting full sync for shared drive '{drive_name}' for user {user.email}")

                            # Get start page token for future incremental syncs (with driveId)
                            start_token_response = await user_drive_data_source.changes_get_start_page_token(
                                driveId=drive_id,
                                supportsAllDrives=True
                            )
                            start_page_token = start_token_response.get("startPageToken")

                            if not start_page_token:
                                self.logger.error(f"Failed to get start page token for shared drive '{drive_name}' (ID: {drive_id}) for user {user.email}")
                                self._sync_ledger.note_skipped_drive()
                                continue

                            self.logger.info(f"📋 Start page token: {start_page_token[:20]}...")

                            # Fetch all files with pagination using files_list
                            current_page_token = None
                            seen_page_tokens: set[str] = set()
                            total_files = 0
                            listing_finished = False
                            search_incomplete = False

                            while True:
                                try:
                                    # Prepare files_list parameters for shared drive
                                    list_params = {
                                        "driveId": drive_id,
                                        "corpora": "drive",
                                        "supportsAllDrives": True,
                                        "includeItemsFromAllDrives": True,
                                        "q": "trashed = false",
                                        "pageSize": 1000,
                                        "fields": DRIVE_WORKSPACE_SYNC_FILES_LIST_FIELDS,
                                    }

                                    if current_page_token:
                                        if current_page_token in seen_page_tokens:
                                            raise GoogleDriveError(
                                                "Google Drive repeated a page token while listing a shared drive"
                                            )
                                        seen_page_tokens.add(current_page_token)
                                        list_params["pageToken"] = current_page_token

                                    # Fetch files from shared drive
                                    self.logger.info(
                                        f"📥 Fetching files page from drive '{drive_name}' for user {user.email} "
                                        f"(token: {current_page_token[:20] if current_page_token else 'initial'}...)"
                                    )
                                    files_response = await user_drive_data_source.files_list(**list_params)

                                    files = files_response.get("files", [])
                                    if files_response.get("incompleteSearch") is True:
                                        self.logger.warning(
                                            "Google Drive reported incompleteSearch while listing shared drive %s",
                                            drive_name,
                                        )
                                        search_incomplete = True

                                    # Process files using common helper method
                                    batch_records, batch_count, total_files = await self._process_drive_files_batch(
                                        files=files,
                                        user_id=user_permission_id,
                                        user_email=user.email,
                                        drive_id=drive_id,  # Use drive ID as external record group ID
                                        is_shared_drive=True,
                                        context_name=f"drive '{drive_name}' for user {user.email}",
                                        batch_records=batch_records,
                                        batch_count=batch_count,
                                        total_counter=total_files,
                                        drive_data_source=user_drive_data_source,
                                        tracked_folder_ids=tracked_folder_ids
                                    )

                                    # Check for next page
                                    current_page_token = files_response.get("nextPageToken")
                                    if not current_page_token:
                                        listing_finished = True
                                        break

                                except Exception as e:
                                    should_break = await self._handle_drive_error(e, drive_name, drive_id, "files")
                                    if should_break:
                                        break

                            # Process remaining records
                            batch_records, batch_count = await self._process_remaining_batch_records(
                                batch_records, f"drive '{drive_name}' for user {user.email}"
                            )
                            await self._delete_trashed_records(
                                user_drive_data_source,
                                driveId=drive_id,
                                corpora="drive",
                                supportsAllDrives=True,
                                includeItemsFromAllDrives=True,
                            )

                            # Without a start token the next run lists the drive again;
                            # saving one here would leave the unlisted pages behind for good.
                            hold = (
                                hold_again(sync_point)
                                if self._sync_ledger.item_failures > drive_failures_before
                                else None
                            )
                            if hold:
                                await self.drive_delta_sync_point.update_sync_point(sync_point_key, hold)
                            if hold is None and not await self._keep_failed_items(sync_point_key, drive_failed):
                                hold = {}  # too many to keep by id: the drive is listed in full again
                                if (sync_point or {}).get(DRIVE_RELISTED):  # the unseen-item check is still owed
                                    await self.drive_delta_sync_point.update_sync_point(
                                        sync_point_key, {DRIVE_RELISTED: True}
                                    )
                            if not listing_finished or search_incomplete or hold is not None:
                                if not listing_finished or search_incomplete:
                                    self._sync_ledger.note_skipped_drive()
                                self.logger.warning(
                                    f"Full listing of shared drive '{drive_name}' was incomplete for user "
                                    f"{user.email}; it will be listed again on the next run"
                                )
                                synced_drive_ids.add(drive_id)
                                continue

                            if (sync_point or {}).get(DRIVE_RELISTED):
                                await self._check_unseen_after_relist(drive_id, user, user_drive_data_source)
                            await self.drive_delta_sync_point.update_sync_point(
                                sync_point_key,
                                {"pageToken": start_page_token, **released(sync_point),
                                 FAILED_ITEMS: sorted(drive_failed), DRIVE_RELISTED: False}
                            )

                            self.logger.info(
                                f"✅ Full sync completed for shared drive '{drive_name}' for user {user.email}. "
                                f"Processed {total_files} files. Saved page token: {start_page_token[:20]}..."
                            )

                        # If pageToken exists (incremental sync)
                        else:
                            self._sync_ledger.note_incremental()
                            self.logger.info(f"🔄 Starting incremental sync for shared drive '{drive_name}' for user {user.email}")

                            current_page_token = page_token
                            total_changes = 0

                            failures_before_retry = self._sync_ledger.item_failures
                            if retry := [str(i) for i in sync_point.get(FAILED_ITEMS) or []]:
                                again = [
                                    m for m in await self._fetch_failed_items(retry, user_drive_data_source)
                                    if m.get("driveId") == drive_id  # moved away: its new place lists it
                                ]
                                if again:
                                    batch_records, batch_count, total_changes = await self._process_drive_files_batch(
                                        files=again,
                                        user_id=user_permission_id,
                                        user_email=user.email,
                                        drive_id=drive_id,
                                        is_shared_drive=True,
                                        context_name=f"drive '{drive_name}' for user {user.email}",
                                        batch_records=batch_records,
                                        batch_count=batch_count,
                                        total_counter=total_changes,
                                        drive_data_source=user_drive_data_source,
                                        tracked_folder_ids=tracked_folder_ids
                                    )
                            retry_failures = self._sync_ledger.item_failures - failures_before_retry
                            drive_held = FolderFailureRuns(sync_point.get(HELD_REMOVED_CHANGES))
                            drive_removal_error: Exception | None = None

                            while True:
                                try:
                                    # Prepare changes_list parameters for shared drive (with driveId)
                                    changes_params = {
                                        "pageToken": current_page_token,
                                        "driveId": drive_id,  # Specify the shared drive
                                        "pageSize": 1000,
                                        "includeRemoved": True,
                                        "restrictToMyDrive": False,  # Include shared files
                                        "supportsAllDrives": True,
                                        "includeItemsFromAllDrives": True,
                                        "fields": DRIVE_WORKSPACE_SYNC_CHANGES_LIST_FIELDS,
                                    }

                                    # Fetch changes
                                    self.logger.info(
                                        f"📥 Fetching changes page from drive '{drive_name}' for user {user.email} "
                                        f"(token: {current_page_token[:20]}...)"
                                    )
                                    changes_response = await user_drive_data_source.changes_list(**changes_params)

                                    changes = changes_response.get("changes", [])

                                    # All non-removed file ids on this page. A newly created
                                    # subtree reports every node here, so descendants fetched
                                    # recursively below must skip anything already flowing
                                    # through this loop.
                                    changes_ids = {
                                        change["file"]["id"]
                                        for change in changes
                                        if not change.get("removed")
                                        and change.get("file")
                                        and change["file"].get("id")
                                    }

                                    # Extract files from changes
                                    files = []
                                    for change in changes:
                                        is_removed = change.get("removed", False)
                                        file_metadata = change.get("file")

                                        if is_removed:
                                            # Deleted, moved to another drive, or only this user lost
                                            # access: removed only once no synced user can open it.
                                            error = await self._bounded_removal(
                                                change.get("fileId"), drive_id, drive_held, sync_point_key,
                                                self._undecided_key(user, drive_id),
                                                partial(
                                                    self._apply_shared_drive_removal,
                                                    change.get("fileId"), user, drive_id, user_drive_data_source,
                                                ),
                                            )
                                            drive_removal_error = drive_removal_error or error
                                            continue

                                        if file_metadata and file_metadata.get("trashed"):
                                            await self._delete_gone_item(file_metadata.get("id"))
                                            continue

                                        if file_metadata:
                                            files.extend(await self._apply_folder_scope_to_change(
                                                file_metadata,
                                                tracked_folder_ids,
                                                changes_ids,
                                                user_drive_data_source,
                                            ))

                                    # Process files using common helper method (only if there are files)
                                    if files:
                                        batch_records, batch_count, total_changes = await self._process_drive_files_batch(
                                            files=files,
                                            user_id=user_permission_id,
                                            user_email=user.email,
                                            drive_id=drive_id,  # Use drive ID as external record group ID
                                            is_shared_drive=True,
                                            context_name=f"drive '{drive_name}' for user {user.email}",
                                            batch_records=batch_records,
                                            batch_count=batch_count,
                                            total_counter=total_changes,
                                            drive_data_source=user_drive_data_source,
                                            tracked_folder_ids=tracked_folder_ids
                                        )

                                    # Get next page token
                                    next_page_token = changes_response.get("nextPageToken")
                                    new_start_page_token = changes_response.get("newStartPageToken")

                                    if next_page_token:
                                        # More pages to fetch
                                        current_page_token = next_page_token
                                        self.logger.info(
                                            f"📄 More pages available for drive '{drive_name}', "
                                            f"continuing with token: {current_page_token[:20]}..."
                                        )
                                    elif new_start_page_token:
                                        # Sync complete, save the new start token for next sync
                                        current_page_token = new_start_page_token
                                        self.logger.info(
                                            f"✅ Sync complete for drive '{drive_name}', "
                                            f"new start token: {current_page_token[:20]}..."
                                        )
                                        break
                                    else:
                                        self.logger.warning(
                                            f"⚠️ No nextPageToken or newStartPageToken found for drive '{drive_name}'"
                                        )
                                        break

                                except Exception as e:
                                    self._sync_ledger.note_incomplete()
                                    should_break = await self._handle_drive_error(e, drive_name, drive_id, "changes")
                                    if should_break:
                                        break

                            # Process remaining records
                            batch_records, batch_count = await self._process_remaining_batch_records(
                                batch_records, f"drive '{drive_name}' for user {user.email}"
                            )

                            # Update sync point with latest page token, unless a change on it
                            # could not be stored: then the feed is read again from where it was. Items read
                            # again by id are carried by their ids, so they hold nothing.
                            hold = (
                                hold_again(sync_point)
                                if self._sync_ledger.item_failures - retry_failures > drive_failures_before
                                else None
                            )
                            if drive_removal_error is not None:
                                # The whole feed was read, so removals undecided alike use their runs together.
                                self._sync_ledger.note_incomplete()
                                if retry or drive_failed:
                                    await self.drive_delta_sync_point.update_sync_point(
                                        sync_point_key, {FAILED_ITEMS: sorted(drive_failed)}
                                    )
                                self.logger.warning(
                                    f"A removed file in drive '{drive_name}' is not settled yet; the drive's "
                                    "changes are read again next run"
                                )
                            elif hold is not None:
                                await self.drive_delta_sync_point.update_sync_point(sync_point_key, hold)
                                self.logger.warning(
                                    f"Some changes in drive '{drive_name}' could not be stored; they are "
                                    "read again next run"
                                )
                            elif not await self._keep_failed_items(sync_point_key, drive_failed):
                                pass  # too many to keep by id: the drive is listed in full again
                            elif current_page_token and current_page_token != page_token:
                                self.logger.info(
                                    f"💾 Updating sync point for drive '{drive_name}' "
                                    f"from {page_token[:20]}... to {current_page_token[:20]}..."
                                )
                                await self.drive_delta_sync_point.update_sync_point(
                                    sync_point_key,
                                    {"pageToken": current_page_token, **released(sync_point),
                                     FAILED_ITEMS: sorted(drive_failed),
                                     # Counts at the limit were kept until now, so a replay gave up again at once.
                                     **({HELD_REMOVED_CHANGES: []} if drive_held.folder_ids() else {})}
                                )
                                self.logger.info(
                                    f"✅ Incremental sync completed for shared drive '{drive_name}' for user {user.email}. "
                                    f"Processed {total_changes} changes."
                                )
                            else:
                                if retry or drive_failed:
                                    await self.drive_delta_sync_point.update_sync_point(
                                        sync_point_key, {FAILED_ITEMS: sorted(drive_failed)}
                                    )
                                self.logger.info(f"Sync point not updated for drive '{drive_name}'")

                        synced_drive_ids.add(drive_id)

                    except Exception as e:
                        self._sync_ledger.note_skipped_drive()
                        error_reason = None
                        error_details = e.error_details if hasattr(e, 'error_details') else []
                        if error_details and isinstance(error_details, list):
                            for detail in error_details:
                                if isinstance(detail, dict) and detail.get("reason") == "teamDriveMembershipRequired":
                                    error_reason = "teamDriveMembershipRequired"
                                    break

                        if error_reason == "teamDriveMembershipRequired":
                            self.logger.warning(
                                f"⚠️ User {user.email} does not have access to shared drive '{drive_name}' (ID: {drive_id}). "
                                f"Skipping this drive."
                            )
                        else:
                            self.logger.error(
                                f"❌ Error syncing files from shared drive '{drive_name}' (ID: {drive_id}) for user {user.email}: {e}",
                                exc_info=True
                            )
                        # Continue processing other drives
                        continue

                self.logger.info(f"✅ Completed syncing shared drives for user {user.email}")

        except Exception as e:
            self.logger.error(f"❌ Error syncing shared drives for user {user.email}: {e}", exc_info=True)
            self._sync_ledger.note_incomplete()
            # Don't raise - continue with user sync completion

        return synced_drive_ids

    async def _get_users_to_sync(self, users: List[AppUser], *, raise_on_error: bool = False) -> List[AppUser]:
        """Narrow the workspace's users down to those active in this deployment. ``raise_on_error`` raises a failed
        read instead of answering that nobody is active."""
        processor = self.data_entities_processor
        all_active_users = await (
            processor.get_all_active_users(raise_on_error=True) if raise_on_error else processor.get_all_active_users()
        )
        active_user_emails = {active_user.email.lower() for active_user in all_active_users}

        # A suspended or archived account cannot be impersonated, and reads nothing at the source.
        matching = [
            user for user in users
            if user.email and user.email.lower() in active_user_emails and user.is_active is not False
        ]
        # No active users at all is a read that failed: whoever set the connector up is one. A cut listing may
        # leave out the one account that matches.
        if self._run_report is not None:  # also called outside a run
            self._run_report.note_nobody_to_sync(
                nobody=bool(users and active_user_emails) and not matching and not self._listing_cut
            )
        return matching

    async def _process_users_in_batches(self, users: List[AppUser]) -> None:
        """
        Process user drives in concurrent batches for improved performance.

        Args:
            users: List of users to process
        """
        try:
            users_to_sync = await self._get_users_to_sync(users)

            self.logger.info(f"Processing {len(users_to_sync)} active users out of {len(users)} total users")

            # Process users in concurrent batches
            for i in range(0, len(users_to_sync), self.max_concurrent_batches):
                batch = users_to_sync[i:i + self.max_concurrent_batches]

                # Run sync for batch of users concurrently
                sync_tasks = [
                    self._run_sync_with_yield(user)
                    for user in batch
                ]

                results = await asyncio.gather(*sync_tasks, return_exceptions=True)
                failed = sum(1 for result in results if isinstance(result, BaseException))
                other_failures = 0
                for user, result in zip(batch, results):
                    if not isinstance(result, BaseException):
                        continue
                    if self._run_report is not None and self._run_report.note_user_failure(result, user.email):
                        continue
                    other_failures += 1
                    self.logger.error(
                        f"❌ Error in Google Drive sync for user {user.email}: {result}", exc_info=result
                    )
                if failed:
                    # A user whose sync raised was not fully listed; stale-record
                    # cleanup must not treat their files as deleted.
                    self._sync_ledger.note_incomplete()
                if other_failures:
                    self.logger.warning(f"{other_failures} user sync(s) in this batch failed")

                # Small delay between batches to prevent overwhelming the API
                await asyncio.sleep(1)

            # After every user's sync, and also when no user is synced: nobody else removes those members.
            try:
                await self._prune_foreign_drives()
            except Exception as e:
                self._sync_ledger.note_incomplete()
                self.logger.error(f"Foreign shared drive members not pruned: {e}", exc_info=True)
            try:
                await self._read_reopened_drives_again()
            except Exception as e:
                self._sync_ledger.note_incomplete()
                self.logger.error(f"Foreign shared drives with a reopened folder not queued: {e}", exc_info=True)
            try:
                await self._check_foreign_limited_subtrees()
            except Exception as e:
                self._sync_ledger.note_incomplete()
                self.logger.error(f"Foreign shared drive limited folders not checked: {e}", exc_info=True)

            self.logger.info("Completed processing all user batches")

        except Exception as e:
            self.logger.error(f"❌ Error processing users in batches: {e}", exc_info=True)
            raise

    async def test_connection_and_access(self) -> bool:
        """Read the admin account from the directory and open its Drive, as the connector does when it syncs.

        Building the clients makes no request, so a service account Google refuses (delegation not set up,
        a deleted key, an admin email that is not an administrator) only shows up when one is made.
        """
        self.logger.info("Testing connection and access to Google Drive enterprise account")
        if not (self.drive_data_source and self.admin_data_source and self.drive_client and self.admin_client):
            self.logger.error("Google clients not initialized. Call init() first.")
            return False
        admin_email = (((self.config or {}).get("credentials") or {}).get("auth") or {}).get("adminEmail")
        try:
            await self.admin_data_source.users_get(userKey=admin_email)
            about = await self.drive_data_source.about_get(fields="user(emailAddress)")
        except Exception as e:
            self.logger.error("Google Workspace refused the connection test: %s", e)
            message = message_for_connection_failure(e, personal=False, admin_email=admin_email, scopes=_delegated_scopes(),
                                                     client_id=self._service_account_client_id())
            if message:
                raise ConnectorInitError(message) from e
            if is_source_outage(e):
                raise
            return False
        if not (about or {}).get("user"):
            self.logger.error("❌ Google Drive connection test returned no account")
            return False
        return True

    def get_signed_url(self, record: Record) -> Optional[str]:
        """Get a signed URL for a specific record."""
        raise NotImplementedError("get_signed_url is not yet implemented for Google Drive enterprise")

    async def _stream_google_api_request(
        self,
        request,
        error_context: str = "download",
        drive_data_source: GoogleDriveDataSource | None = None,
    ) -> AsyncGenerator[bytes, None]:
        """Stream a Drive media request. ``MediaIoBaseDownload`` stays in this module so tests can patch it."""
        source = drive_data_source or self.drive_data_source
        if not source:
            raise connector_not_ready(self.display_name)
        async for chunk in stream_media_request(
            source.execute,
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

    async def _materialize_shortcuts(
        self,
        files: List[dict],
        drive_data_source: Optional[GoogleDriveDataSource],
        user_email: str,
    ) -> List[dict]:
        if not any(is_shortcut_mime(item.get("mimeType")) for item in files):
            return files
        source = drive_data_source or self.drive_data_source

        async def get_metadata(file_id: str) -> Optional[dict]:
            try:
                return await source.files_get(
                    fileId=file_id,
                    supportsAllDrives=True,
                    fields=DRIVE_WORKSPACE_SYNC_FILE_RESOURCE_FIELDS,
                )
            except HttpError as error:
                if error.resp.status in (
                    HttpStatusCode.NOT_FOUND.value,
                    HttpStatusCode.FORBIDDEN.value,
                ) and not is_retryable_403(error):
                    return None
                raise

        async def list_children(folder_id: str, seen_ids: set) -> List[dict]:
            async def provider() -> GoogleDriveDataSource:
                return source

            async def collect(*, drive_scoped: bool) -> List[dict]:
                found: List[dict] = []
                async for batch in fetch_folder_children(
                    folder_id,
                    seen_ids,
                    provider,
                    fields=DRIVE_WORKSPACE_SYNC_FILES_LIST_FIELDS,
                    drive_scoped=drive_scoped,
                ):
                    found.extend(batch)
                return found

            try:
                return await collect(drive_scoped=True)
            except HttpError as error:
                # corpora=drive needs membership, which is not tracked per user here; a
                # target in another shared drive is listed through the user corpus, as
                # shared-with-me folders are.
                if "teamDriveMembershipRequired" not in drive_http_reasons(error):
                    raise
                return await collect(drive_scoped=False)

        return await materialize_drive_shortcuts(
            files,
            get_metadata=get_metadata,
            list_children=list_children,
            seen=set(),
            cache=self._shortcut_cache.setdefault((user_email or "").lower(), {}),
            logger=self.logger,
        )

    async def _get_file_metadata_from_drive(
        self,
        file_id: str,
        drive_service,
        drive_data_source: GoogleDriveDataSource | None = None,
    ) -> Dict:
        """
        Get file metadata from Google Drive API.

        Args:
            file_id: Google Drive file ID
            drive_service: Google Drive service client

        Returns:
            Dictionary with file metadata including mimeType
        """
        try:
            if not drive_data_source:
                if (
                    self.drive_data_source
                    and drive_service is self.drive_data_source.client
                ):
                    drive_data_source = self.drive_data_source
                else:
                    drive_data_source = self._with_metadata(GoogleDriveDataSource(
                        drive_service,
                        executor=self._drive_executor,
                        resilience=self.resilience,
                    ))
            metadata_request = drive_service.files().get(
                fileId=file_id,
                fields=DRIVE_STREAM_FILE_GET_FIELDS,
                supportsAllDrives=True,
            )
            return await drive_data_source.execute(metadata_request.execute)
        except HttpError as http_error:
            self.logger.error(f"Error fetching file metadata from Drive: {str(http_error)}")
            raise map_source_status(
                http_error.resp.status, connector=self.display_name
            ) from http_error
        except Exception as e:
            self.logger.error(f"Error getting file metadata: {str(e)}")
            raise to_stream_error(e, connector=self.display_name) from e

    async def _build_delegated_client(self, user_email: str) -> object:
        """
        Build a Drive service client impersonating user_email. Raises on failure
        instead of silently substituting the service account, so the caller (the
        impersonation fallback loop) can tell a real impersonation apart from a
        failed one and correctly try the next candidate.
        """
        self.logger.info(f"Using user impersonation for user: {user_email}")
        user_drive_client = await GoogleClient.build_from_services(
            service_name="drive",
            logger=self.logger,
            config_service=self.config_service,
            is_individual=False,  # Enterprise connector
            version="v3",
            user_email=user_email,  # Impersonate this user
            connector_instance_id=self.connector_id
        )
        self.logger.info(f"User-specific client created for {user_email}")
        return user_drive_client.get_client()

    async def _get_drive_service_for_user(self, user_email: Optional[str] = None) -> object:
        """
        Get the appropriate Google Drive service client. Impersonates user_email
        when given (raising if impersonation fails); otherwise uses the service
        account client.

        Args:
            user_email: Optional user email to impersonate

        Returns:
            Google Drive service client
        """
        if user_email:
            return await self._build_delegated_client(user_email)

        if not self.drive_client:
            raise connector_not_ready(self.display_name)
        self.logger.info("Using service account drive client")
        return self.drive_client.get_client()

    async def _group_member_candidates(self, record: Record) -> list[User]:
        """Members of the groups granted on a record or above it, to impersonate when no user is granted.

        A file shared only with a group names no user, so without this it fell straight
        to the service account, which cannot open a file in someone's My Drive.
        """
        candidates: list[User] = []
        seen: set[str] = set()
        try:
            groups = await self.data_entities_processor.get_groups_with_access_to_record(record)
        except Exception as e:
            self.logger.warning(f"Could not read the groups granted on record {record.id}: {e}")
            return candidates
        for group in groups:
            if _is_audience_group(group.source_user_group_id):
                continue  # not a Workspace group: the directory has nothing to list, and the owner is granted too
            try:
                members = await self._fetch_group_members(group.source_user_group_id, include_derived=True)
            except Exception as e:
                self.logger.warning(f"Could not list the members of group {group.source_user_group_id}: {e}")
                continue
            for member in members:
                email = (member.get("email") or "").lower()
                if member.get("type", "USER") != "USER" or not email or email in seen:
                    continue
                seen.add(email)
                candidates.append(User(email=email))
                if len(candidates) >= MAX_IMPERSONATION_CANDIDATES:
                    return candidates
        return candidates

    async def _get_drive_service_with_fallback(
        self,
        candidates: List[User],
        call: Callable[[object], Awaitable[object]],
    ) -> Tuple[object, Optional[str], object]:
        """
        Try `call(drive_service)` for each candidate (in order), impersonating that
        user's email. Moves on to the next candidate only when the failure is a
        domain-wide-delegation authorization error — Drive surfaces this as
        'unauthorized_client' when the impersonated user isn't covered by this
        connector's service-account delegation (e.g. they belong to a different
        Workspace/tenant than the one this connector syncs). Any other failure (file
        not found, transient network error, etc.) is raised immediately since trying
        another user wouldn't help and would misrepresent the real error.

        Falls back to the service account once every candidate has failed with a
        delegation error. Returns (drive_service, resolved_email, call_result) — the
        latter is None for resolved_email when it fell back to the service account.
        """
        for user in candidates:
            email = user.email
            if not email:
                continue
            drive_service = await self._get_drive_service_for_user(email)
            try:
                result = await call(drive_service)
                return drive_service, email, result
            except Exception as e:
                if not is_delegation_error(e):
                    raise
                self.logger.warning(
                    f"Domain-wide delegation not authorized for {email}; trying next impersonation candidate"
                )
                continue

        if candidates:
            self.logger.warning(
                f"All {len(candidates)} impersonation candidate(s) failed delegation for record; falling back to service account"
            )
        drive_service = await self._get_drive_service_for_user(None)
        result = await call(drive_service)
        return drive_service, None, result

    async def stream_record(self, record: Record, user_id: Optional[str] = None, convertTo: Optional[str] = None) -> StreamingResponse:
        """
        Stream a record from Google Drive.

        Args:
            record: Record object containing file information
            user_id: Optional user ID to use for impersonation
            convertTo: Optional format to convert to (e.g., "application/pdf")

        Returns:
            StreamingResponse with file content
        """
        try:
            file_id = record.external_record_id
            file_name = record.record_name

            if not file_id:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail="File ID not found in record"
                )
            self.logger.info(f"Streaming Drive file: {file_id}, convertTo: {convertTo}")

            # If the caller already told us exactly who to impersonate, try that first —
            # no need to search permission holders. resolve_explicit_user raises if a
            # given user_id can't be resolved, so an unidentified caller never reaches
            # the broader search.
            preferred_user = await resolve_explicit_user(self.logger, self.data_entities_processor, user_id)
            candidates: List[User] = [preferred_user] if preferred_user else []

            # A caller from outside this Workspace — an external collaborator who has
            # since signed up — can never be impersonated, because the service account's
            # delegation covers the synced domain only. Back them with the record's other
            # permission holders, who can be. Safe because the route authorized this
            # caller before streaming: impersonation picks whose credentials fetch the
            # bytes, not who may read them. An empty membership set proves nothing about
            # the caller, so it takes the same fallback.
            preferred_is_impersonable = (
                preferred_user is not None
                and bool(self.synced_user_emails)
                and (preferred_user.email or "").lower() in self.synced_user_emails
            )
            if not preferred_is_impersonable:
                seen = {(user.email or "").lower() for user in candidates}
                fallback = await get_impersonation_candidates(
                    self.data_entities_processor, record.id, self.synced_user_emails, self.logger
                )
                candidates.extend(
                    user for user in fallback if (user.email or "").lower() not in seen
                )
                if not candidates:
                    candidates = await self._group_member_candidates(record)
                if not candidates:
                    self.logger.warning(f"No user found with permission to node: {record.id}, falling back to service account")

            drive_service, resolved_email, file_metadata = await self._get_drive_service_with_fallback(
                candidates,
                lambda service: self._get_file_metadata_from_drive(file_id, service),
            )
            if resolved_email:
                self.logger.info(f"Streaming Drive file {file_id} as {resolved_email}")
            if (
                self.drive_data_source
                and drive_service is self.drive_data_source.client
            ):
                drive_data_source = self.drive_data_source
            else:
                drive_data_source = self._with_metadata(GoogleDriveDataSource(
                    drive_service,
                    executor=self._drive_executor,
                    resilience=self.resilience,
                ))

            mime_type = file_metadata.get("mimeType", "application/octet-stream")
            if is_shortcut_mime(mime_type):
                target_id, _target_mime = shortcut_target(file_metadata)
                if not target_id:
                    raise HTTPException(
                        status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value,
                        detail="This Google Drive shortcut has no target",
                    )
                file_id = target_id
                file_metadata = await self._get_file_metadata_from_drive(
                    file_id, drive_service, drive_data_source
                )
                mime_type = file_metadata.get("mimeType", "application/octet-stream")

            if is_not_exportable(mime_type):
                raise HTTPException(
                    status_code=HttpStatusCode.UNSUPPORTED_MEDIA_TYPE.value,
                    detail="This Google Drive file type cannot be exported",
                )

            wants_pdf = convertTo == MimeTypes.PDF.value
            export_mime = export_mime_for(mime_type, pdf=wants_pdf)
            if export_mime:
                extension = export_extension_for(mime_type, pdf=wants_pdf)

                async def _token() -> str:
                    credentials = getattr(getattr(drive_service, "_http", None), "credentials", None)
                    token = getattr(credentials, "token", None)
                    if not token:
                        raise connector_not_ready(self.display_name)
                    return token

                streamer = GoogleExportStreamer(
                    drive_service=drive_service,
                    execute=drive_data_source.execute,
                    get_access_token=_token,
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
                self.logger.info(f"Converting file to PDF: {file_name}")
                directory = owned_mkdtemp(CONVERSION_PREFIX, pin_while_alive=False)
                try:
                    input_path = safe_conversion_input(directory, resolve_extension(file_metadata) or "bin")
                    try:
                        with open(input_path, "wb") as handle:
                            request = drive_service.files().get_media(
                                fileId=file_id,
                                supportsAllDrives=True,
                            )
                            downloader = MediaIoBaseDownload(
                                handle, request, chunksize=_DRIVE_DOWNLOAD_CHUNK_SIZE
                            )
                            done = False
                            while not done:
                                _status, done = await drive_data_source.execute(downloader.next_chunk)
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

            request = drive_service.files().get_media(
                fileId=file_id,
                supportsAllDrives=True,
            )
            return create_stream_record_response(
                self._stream_google_api_request(
                    request,
                    error_context="file download",
                    drive_data_source=drive_data_source,
                ),
                filename=download_filename(file_name, resolve_extension(file_metadata)),
                mime_type=mime_type,
                fallback_filename=f"record_{record.id}",
            )
        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Error streaming record: {str(e)}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    async def run_incremental_sync(self) -> None:
        """Run incremental sync for Google Drive enterprise."""
        raise NotImplementedError("run_incremental_sync is not yet implemented for Google Drive enterprise")

    def handle_webhook_notification(self, notification: Dict) -> None:
        """Handle webhook notifications from Google Drive."""
        raise NotImplementedError("handle_webhook_notification is not yet implemented for Google Drive enterprise")

    async def reindex_records(self, records: List[Record]) -> None:
        """Reindex records for Google Drive enterprise."""
        # Every grant this reindex writes, on whichever path: see _note_grants.
        granted: list[Permission] = []
        token = _reindex_grants.set(granted)
        try:
            # Folder sharing may have changed since an earlier call cached it.
            self._parent_grant_cache = {}
            self._grant_emails_this_run = {}
            if not records:
                self.logger.info("No records to reindex")
                return

            self.logger.info(f"Starting reindex for {len(records)} Google Drive enterprise records")

            if not self.drive_data_source:
                self.logger.error("Drive data source not initialized. Call init() first.")
                raise Exception("Drive data source not initialized. Call init() first.")

            # Check records at source for updates
            org_id = self.data_entities_processor.org_id
            updated_records = []
            non_updated_records = []
            unreadable: list[Record] = []
            for record in records:
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(org_id, record)
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records.append((updated_record, permissions))
                    else:
                        non_updated_records.append(record)
                except _ItemReadFailed:
                    unreadable.append(record)
                except Exception as e:
                    self.logger.error(f"Error checking record {record.id} at source: {e}")
                    continue

            if unreadable:
                # Skipped, not processed: the caller marked them NOT_STARTED for this run. FAILED is what a
                # retry of failed records selects, so they are reindexed once their permissions can be read.
                self.logger.warning(f"{len(unreadable)} records were not reindexed: their permissions could not be read")
                await self.data_store_provider.compare_and_set_indexing_status(
                    [r.id for r in unreadable], ProgressStatus.NOT_STARTED.value, ProgressStatus.FAILED.value
                )

            # Update DB only for records that changed at source
            if updated_records:
                await self.data_entities_processor.on_new_records(updated_records)
                _note_grants(p for _, permissions in updated_records for p in permissions)
                self.logger.info(f"Updated {len(updated_records)} records in DB that changed at source")
            # After the grants are committed: membership resolves the principals they created. Now, not at the next
            # sync, whose reaper may also have judged a membership while these grants were being written.
            await self._flush_external_app_users(
                {e for p in granted if (e := self._external_collaborator(p.entity_type, p.email))}
            )

            # Publish reindex events for non updated records
            if non_updated_records:
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.info(f"Published reindex events for {len(non_updated_records)} non updated records")
        except Exception as e:
            self.logger.error(f"Error during Google Drive enterprise reindex: {e}", exc_info=True)
            raise
        finally:
            _reindex_grants.reset(token)

    async def _check_and_fetch_updated_record(
        self, org_id: str, record: Record
    ) -> Optional[Tuple[Record, List[Permission]]]:
        """Fetch record from Google Drive and return data for reindexing if changed."""
        try:
            file_id = record.external_record_id
            record_group_id = record.external_record_group_id

            if not file_id:
                self.logger.warning(f"Missing file_id for record {record.id}")
                return None

            candidates = await get_impersonation_candidates(
                self.data_entities_processor, record.id, self.synced_user_emails, self.logger
            ) or await self._group_member_candidates(record)
            if not candidates:
                self.logger.warning(f"No user found with permission to node: {record.id}")
                return None

            async def _fetch_as_user(drive_service: object) -> Tuple[Optional[str], Optional[str], Dict]:
                if (
                    self.drive_data_source
                    and drive_service is self.drive_data_source.client
                ):
                    user_drive_data_source = self.drive_data_source
                else:
                    user_drive_data_source = self._with_metadata(GoogleDriveDataSource(
                        drive_service,
                        executor=self._drive_executor,
                        resilience=self.resilience,
                    ))
                fields = 'user(displayName,emailAddress,permissionId)'
                user_about = await user_drive_data_source.about_get(fields=fields)
                api_user_id = user_about.get('user', {}).get('permissionId')
                api_user_email = user_about.get('user', {}).get('emailAddress')
                metadata = await user_drive_data_source.files_get(
                    fileId=file_id,
                    supportsAllDrives=True,
                    fields=DRIVE_WORKSPACE_FILE_GET_FIELDS,
                )
                return api_user_id, api_user_email, metadata

            try:
                drive_service, resolved_email, fetch_result = await self._get_drive_service_with_fallback(
                    candidates, _fetch_as_user
                )
            except HttpError as e:
                if e.resp.status == HttpStatusCode.NOT_FOUND.value:
                    self.logger.warning(f"File {file_id} not found at source")
                    return None
                raise

            api_user_id, api_user_email, file_metadata = fetch_result

            if (
                self.drive_data_source
                and drive_service is self.drive_data_source.client
            ):
                user_drive_data_source = self.drive_data_source
            else:
                user_drive_data_source = self._with_metadata(GoogleDriveDataSource(
                    drive_service,
                    executor=self._drive_executor,
                    resilience=self.resilience,
                ))
            user_email = api_user_email or resolved_email
            # _process_drive_item keys off user_email only and ignores user_id (shared-drive
            # sync passes "" for it), so a missing permissionId must not abort the reindex.
            user_id = api_user_id or ""

            if not user_id:
                self.logger.warning(f"Failed to get user permissionId for {user_email}")

            if not file_metadata:
                self.logger.warning(f"File {file_id} not found at source")
                return None

            # An item in a shared drive that carries no record group reached us through an
            # individual grant out of a drive this connector never enumerates. Re-deriving
            # that shape from metadata would drop its shared-with-me group: `shared` is unset
            # on shared drive items, and a reader cannot list permissions to rebuild it from
            # permissionDetails.
            in_shared_drive = 'driveId' in file_metadata
            is_shared_with_me = in_shared_drive and record_group_id is None

            # Use existing logic to detect changes and transform to FileRecord
            record_update = await self._process_drive_item(
                file_metadata,
                user_id,
                user_email,
                record_group_id,
                is_shared_drive=in_shared_drive and not is_shared_with_me,
                drive_data_source=user_drive_data_source,
                force_shared_with_me=is_shared_with_me,
                # An unreadable item is not an unchanged one: it is not re-queued with the grants stored.
                raise_on_failure=True,
            )

            if not record_update or record_update.is_deleted:
                return None

            record_update.record.id = record.id
            # Only new content goes through the write path, which queues indexing for it. Reading the
            # permissions marks every record updated, and an already-indexed record written that way is
            # not queued again, so a reindex of unchanged files did nothing. Sharing or a rename is applied
            # here, and the record is then re-queued like any unchanged one.
            if record_update.content_changed:
                self.logger.info(f"Record {file_id} has changed at source. Updating.")
                return (record_update.record, record_update.new_permissions)
            if record_update.is_updated:
                await self._handle_record_updates(record_update)

            return None

        except _ItemReadFailed:
            raise
        except Exception as e:
            self.logger.error(f"Error checking Google Drive enterprise record {record.id} at source: {e}")
            return None

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> FilterOptionsResponse:
        if filter_key == SyncFilterKey.DRIVE_IDS:
            return await self._get_shared_drive_options(page, limit, search, cursor)
        raise ValueError(f"Unsupported filter key: {filter_key}")

    async def cleanup(self) -> None:
        """Cleanup resources when shutting down the connector."""
        try:
            self.logger.info("Cleaning up Google Drive enterprise connector resources")

            await self._release_thread_lease()

            # Clear data source references
            if hasattr(self, 'drive_data_source') and self.drive_data_source:
                self.drive_data_source = None

            if hasattr(self, 'admin_data_source') and self.admin_data_source:
                self.admin_data_source = None

            # Clear client references
            if hasattr(self, 'drive_client') and self.drive_client:
                self.drive_client = None

            if hasattr(self, 'admin_client') and self.admin_client:
                self.admin_client = None

            # Clear config
            self.config = None

            self.logger.info("Google Drive enterprise connector cleanup completed")

        except Exception as e:
            self.logger.error(f"❌ Error during cleanup: {e}")
    
    def _pass_drive_ids_filter(self, drive_id: str) -> bool:
        """Return True if drive_id passes the configured DRIVE_IDS filter.

        Mirrors SharePoint's `_pass_site_ids_filters`: IN keeps only listed drives,
        NOT_IN excludes listed drives, empty filter allows all.
        """
        drive_ids_filter = self.sync_filters.get(SyncFilterKey.DRIVE_IDS)
        if drive_ids_filter is None or drive_ids_filter.is_empty():
            return True

        filter_drive_ids = drive_ids_filter.value
        if not isinstance(filter_drive_ids, list):
            return True

        if not drive_id:
            self.logger.warning("Drive ID is empty or None, skipping")
            return False

        operator = drive_ids_filter.get_operator()
        operator_str = operator.value if hasattr(operator, 'value') else str(operator)

        if operator_str == FilterOperator.IN:
            return drive_id in filter_drive_ids
        if operator_str == FilterOperator.NOT_IN:
            return drive_id not in filter_drive_ids

        self.logger.warning(f"Unknown filter operator '{operator_str}' for DRIVE_IDS filter, allowing drive")
        return True

    async def _get_shared_drive_options(
        self,
        page: int,
        limit: int,
        search: Optional[str],
        cursor: Optional[str] = None,
    ) -> FilterOptionsResponse:
        if not self.drive_data_source:
            return FilterOptionsResponse(
                success=False, options=[], page=page, limit=limit,
                has_more=False, message="Drive data source not initialized",
            )
        # Single quotes inside the term would break the Drive query syntax, so escape them.
        escaped_search = search.strip().replace("'", "\\'") if search else ""
        q = f"name contains '{escaped_search}'" if escaped_search else None
        try:
            result = await self.drive_data_source.drives_list(
                pageSize=limit,
                pageToken=cursor or None,
                q=q,
                useDomainAdminAccess=True,
            )
        except HttpError as e:
            self.logger.error("HTTP error returned status %s while fetching shared drive filter options: %s",
                e.resp.status, 
                e,
            )
            raise
        except HttpLib2Error as e:
            self.logger.error("httplib2 error while fetching shared drive filter options: %s", e)
            raise

        drives = result.get("drives", [])
        next_token = result.get("nextPageToken")
        options = [
            FilterOption(id=d["id"], label=d.get("name") or d["id"])
            for d in drives if d.get("id")
        ]
        return FilterOptionsResponse(
            success=True, options=options, page=page,
            limit=limit, has_more=bool(next_token), cursor=next_token or None,
        )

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
        """Create a new instance of the Google Drive enterprise connector."""
        return GoogleDriveTeamConnector(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
