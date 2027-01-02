import asyncio
import hashlib
import json
import logging
import mimetypes
import random
import re
import uuid
import weakref
from collections import Counter
from collections.abc import AsyncIterator, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial, wraps
from logging import Logger
from typing import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Tuple,
)

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

# Base connector and service imports
from app.config.configuration_service import (
    NO_CHANGE,
    ConfigurationService,
    update_config_changed,
)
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
    ActionItem,
    BaseConnector,
    IncompleteSyncError,
    replace_action_item,
)
from app.connectors.core.base.connector.failure_notices import (
    INCOMPLETE,
    INIT_FAILED,
    RECONNECT,
    SYNC_FAILED,
    ReconnectRequiredError,
    SyncIncompleteError,
    SyncRunState,
    forget_notices,
    notify_init_failed,
    reports_failed_sync,
)
from app.connectors.core.base.connector.stream_purpose import is_streaming_for_indexing
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    map_source_status,
    not_found_at_source,
    raise_for_stream_fetch,
    to_stream_error,
)
from app.connectors.core.base.source_metadata import (
    apply_source_metadata,
    held_metadata,
    source_metadata,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
)
from app.connectors.core.constants import (
    CONNECTOR_EMAIL_IDENTITY_INFO,
    ConnectorStateKeys,
    IconPaths,
)
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
)
from app.connectors.core.registry.connector_builder import (
    AuthField,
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
    FilterOption,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    OptionSourceType,
    SyncFilterCheck,
    SyncFilterKey,
    load_connector_filters,
    read_saved_filters,
)
from app.connectors.core.registry.folder_id_scope import (
    Ancestry,
    FolderIdScope,
    FolderIdScoped,
    ScopeOutcome,
    ScopeRemoval,
    check_records,
    forget_applied_scope,
    scope_applied,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.run_context import log_sync_finished, note_unread_parts
from app.connectors.core.sync.sync_coordinator import process_identity
from app.connectors.core.sync.sync_errors import SyncErrorCode
from app.connectors.sources.atlassian.core.people import (
    WITHDRAW_CONFIRMATIONS,
    absent_accounts_due,
)
from app.connectors.sources.box import expiry

# App-specific Box client imports
from app.connectors.sources.box.acl import (
    AclRead,
    has_no_collaborations,
    link_grants,
    read_item_acl,
)
from app.connectors.sources.box.attributes import BoxAttributes
from app.connectors.sources.box.common.apps import BoxApp
from app.connectors.sources.box.events import (
    LEFT_TRIGGER,
    MOVED_ASKS_PER_RUN,
    NO_DRIVE,
    OWNER_WALK_CALLS_PER_RUN,
    WALK_AND_LEFT_TRIGGER,
    EventReconciler,
    Mark,
)
from app.connectors.sources.box.expiry import EXPIRY_PASSED, ExpirySchedule
from app.connectors.sources.box.governor import (
    BudgetExhausted,
    BudgetLedger,
    CallClass,
    GovernorRefusal,
    GovernorSettings,
    RateGovernor,
    call_class,
    governor_for,
    process_share,
)
from app.connectors.sources.box.pickers import _READS_AT_ONCE, BoxFilterPickers
from app.connectors.sources.box.scope import (
    FOLDER_FILTER,
    OWNER_FILTER,
    BoxScope,
    Check,
    box_folder_id,
    owner_key,
    owner_keys,
    owner_view_place,
    value_problems,
)
from app.connectors.sources.box.state import (
    ASKS_CAP,
    CHECKPOINT_EVERY,
    GAP,
    SCOPE_CHANGED,
    SPARE_RUNS,
    V2_REPAIR,
    WALK_INCOMPLETE,
    Anchor,
    OwedWalk,
    OwnerScopeState,
    SweepAsks,
    WalkCheckpoint,
    WalkState,
)
from app.connectors.sources.box.walk import KEEP_PARENT, BoxWalk, Listing
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.ee.permission_sync.box import BoxPermissionsMixin

# Model imports
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    SourcePerson,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.conditions import EdgeSpec
from app.services.notification.types import NotificationSeverity, NotificationType
from app.sources.client.box.box import (
    CALLER_REFUSALS,
    BoxCCGConfig,
    BoxClient,
    BoxResponse,
    IdentityUnusable,
    SignInRefused,
)
from app.sources.external.box.box import ALL_FILES_ID, BoxDataSource
from app.utils import error_class
from app.utils.api_call import ApiCallError
from app.utils.error_class import log_skipped_part
from app.utils.log_redaction import redact_error_for_log
from app.utils.streaming import create_stream_record_response, stream_content
from app.utils.time_conversion import get_epoch_timestamp_in_ms

# The card's item while the monthly bulk call cap holds walks and indexing back.
BULK_CAP_ITEM = "box_bulk_cap"
# An index fetch at the cap is answered 429 with this Retry-After; indexing's deferral waits it out.
BULK_CAP_RETRY_AFTER = 3600
REINDEX_CHUNK = 50
# How many others are asked for a file at most, one after the other, when its owner cannot be (``_file_readers``).
OTHER_READERS = 5
# Owner hints kept for folders (``remember_picked_owner``, ``_save_chosen_owner_hints``), and chosen folders a look for
# their owner did not find (``_save_unfound``).
_MAX_OWNER_HINTS = 500
# How long the users no walk reads are not asked again about a chosen folder none of them found: one of them may be
# given it later (``_read_unfound``).
UNFOUND_RECHECK_MS = 24 * 3600 * 1000
# Owners kept for folders the folder browser offered, or a look among the users no walk reads found
# (``remember_browsed_owners``): the browser lists many more folders than a filter names.
_MAX_BROWSED_OWNERS = 2000
REQUEUE_PAGE = 500
# The words indexing writes into the reason of a record it stopped asking for after a day of 429s (``rate_limited_gave_up``
# in app/utils/user_errors.py; a test holds the two together).
_GAVE_UP_ON_RATE_LIMIT = "kept limiting how often PipesHub can read from it"


def gave_up_on_rate_limit(reason: object) -> bool:
    return isinstance(reason, str) and _GAVE_UP_ON_RATE_LIMIT in reason


def _weakly(method: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
    """A callback that does not keep its connector alive: a connector dropped without cleanup() must free its threads."""
    ref = weakref.WeakMethod(method)

    async def call(*args: object) -> None:
        bound = ref()
        if bound is not None:
            await bound(*args)

    return call


ITEM_FIELDS = (
    'type,id,name,size,created_at,modified_at,path_collection,etag,sha1,shared_link,'
    'owned_by,created_by,modified_by,has_collaborations,file_version,content_modified_at,item_status'
)


def content_revision(entry: dict) -> str | None:
    """What tells a file's content apart: its SHA-1, else its version. A rename or a move changes the etag but neither
    of these, so it is not indexed again. A folder keeps its etag."""
    if entry.get('type') != 'file':
        return entry.get('etag')
    return entry.get('sha1') or (entry.get('file_version') or {}).get('id') or entry.get('etag')


def item_fields() -> str:
    """What a listing asks for: the item's own fields and any the source metadata reader adds."""
    return ','.join([ITEM_FIELDS, *source_metadata().box_fields()])


# The accounts holding a grant on a stored record that the sweep asks about it, at most, once its owners do not see it.
SWEEP_GRANTEES = 10
# The same for an item that moved out of reach, whose own grants go only when everyone who holds one was asked.
MOVED_GRANTEES = 100
# How many folders above a stored record the sweep reads for the groups with a grant there.
SWEEP_FOLDER_HOPS = 64
# The most reads owed for what a returning account left behind, so that no list of marks grows with an account.
LEFT_BEHIND_READS = 200


@dataclass
class _Sweep:
    """What one sweep of stored records found, by external id. ``shown``: Box showed it to someone asked; ``writes`` and
    ``ungranted`` are what those reads change, written once every read is in. ``failed``: an ask failed with an error
    that is not final, so, unless someone showed it, the full sync in progress keeps it. ``kinds``: what the sweep asked
    about, and whether each is a folder. ``owner_seen``: the owner the walk saw an item under, if it saw one."""

    owner_seen: Callable[[str], Optional[str]]
    shown: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)
    kinds: dict[str, bool] = field(default_factory=dict)
    writes: list[RecordUpdate] = field(default_factory=list)
    ungranted: list[str] = field(default_factory=list)
    # The item's owner read it and Box named the trash; after a gap walk such a record is deleted.
    trashed_by_owner: set[str] = field(default_factory=set)
    # Unlicensed, nobody asked showed it and a group holds it whose members were not read: kept, and not counted as a
    # failed ask, since no licence-less run can answer it.
    held: set[str] = field(default_factory=set)
    # Not everyone who holds a grant on it was asked. None in the sweep of a full sync, which takes no grant for it.
    unasked: set[str] | None = None
    # Folders stored where Box has them, or asked about too: what someone shows goes into the nearest of those above it.
    placed: set[str] = field(default_factory=set)


# Box statuses of an account that can sign in; `inactive` cannot (User resource, https://developer.box.com/reference/resources/user/).
SIGN_IN_STATUSES = frozenset({'active', 'cannot_delete_edit', 'cannot_delete_edit_upload'})
# The keep-available setting is a User--Full field, answered only when asked for, and asking replaces the standard set.
USER_FIELDS = 'type,id,name,login,status,job_title,is_collaborated_content_available_when_owner_inactive'
USERS_PAGE = 1000
# Read as the service account after Box refused As-User with a 401: whether the account can sign in, and whether Box keeps its
# content available to its collaborators while it cannot.
ACCOUNT_STATUS_FIELDS = 'status,is_collaborated_content_available_when_owner_inactive'


# The enterprise events the connector acts on, by what they change, in Box's names
# (https://developer.box.com/reference/get-events/). Box takes a misspelt name in the `event_type` filter without an
# error and then never sends that type, so a test pins these names.
# Who can read an item: a collaboration added, accepted, given another role or removed, and a collaborator's end date
# set or moved (Box logs nothing when that date passes: ``expiry.py``).
_COLLABORATION_EVENTS = frozenset({
    'COLLABORATION_INVITE', 'COLLABORATION_ACCEPT', 'COLLABORATION_ROLE_CHANGE', 'COLLABORATION_REMOVE',
    'COLLABORATION_EXPIRATION', 'UPDATE_COLLABORATION_EXPIRATION',
})
# Groups and their members, and accounts created, changed (deactivated, say) or deleted. Their source is a group or a
# user, never an item, and every run reads the users, groups and members again before it reads any event.
_DIRECTORY_EVENTS = frozenset({
    'GROUP_ADD_USER', 'GROUP_REMOVE_USER', 'GROUP_CREATION', 'GROUP_EDITED', 'GROUP_DELETION',
    'NEW_USER', 'EDIT_USER', 'DELETE_USER',
})
# An item's content, place or sharing.
_ITEM_EVENTS = frozenset({
    'UPLOAD', 'EDIT', 'ITEM_MODIFY', 'FILE_VERSION_RESTORE', 'MOVE', 'RENAME', 'COPY', 'DELETE', 'UNDELETE',
    'SHARE', 'UNSHARE', 'ITEM_SHARED_UPDATE',
    # A metadata instance (a classification among them) added, changed or removed moves no timestamp of the item.
    'METADATA_INSTANCE_CREATE', 'METADATA_INSTANCE_UPDATE', 'METADATA_INSTANCE_DELETE',
})
# Every other type is skipped unread. Box also logs reads, PipesHub's own among them: each download for indexing is a
# DOWNLOAD event, and reading the file it names again would have indexing fetch it again, so a file that never finishes
# indexing would be read and downloaded on every sync.
BOX_EVENTS_ACTED_ON = _COLLABORATION_EVENTS | _DIRECTORY_EVENTS | _ITEM_EVENTS
GAP_WALK_ITEM = "box_gap_walk_stopped"
# The collaboration history a full sync replays (``admin_logs``): every grant and removal, so a share that was removed
# later is read as Box has it now rather than resurrected, and every end date set or moved, so the date is learned.
EXPIRY_HISTORY_TYPES = ('COLLABORATION_EXPIRATION', 'UPDATE_COLLABORATION_EXPIRATION')
_GRANT_HISTORY_TYPES = ('COLLABORATION_INVITE', 'COLLABORATION_ACCEPT', 'COLLABORATION_REMOVE')
SHARE_HISTORY_TYPES = (*_GRANT_HISTORY_TYPES, *EXPIRY_HISTORY_TYPES)
# The one replay from the start that a version which learns end dates owes (``_catch_up_share_history``), by stage: the
# end-date events first (few pages), then the grants, as an invite made with a date may be all Box logged of it.
_CATCH_UP_TYPES = {"expiry": EXPIRY_HISTORY_TYPES, "grants": _GRANT_HISTORY_TYPES}
_CATCH_UP_NEXT = {"expiry": "grants", "grants": "read"}
CATCH_UP_KEY = "box/share_history_catch_up"

# Box service accounts and app users sign in under this domain.
_BOX_APP_LOGIN_DOMAIN = '@boxdevedition.com'

_SIGN_IN_REFUSED = (
    "Box refused this connector's sign-in, even with a new token. In the Box Admin Console, check that the app is "
    "still authorized and enabled, and that the connector's settings hold its current client ID and secret."
)
_EVENTS_REFUSED = ("to read its event stream, so changes made in Box to files, folders and their sharing, removals among "
                   "them, are not applied until that permission is restored. Accounts Box deletes or deactivates, and "
                   "members removed from a group, still lose access, as the user and group lists are read every sync. A "
                   "manual Full sync reads all of Box again, at the cost of a full walk now and another once the "
                   "permission is restored")
_REAUTHORIZE = "then have a Box admin re-authorize the app in the Box Admin Console."
# Polls in a row that Box refuses with a 4xx that does not name the position before the position is taken as lost and
# the run walks from an anchor taken now: once a streak, as a walk costs a call for every item in Box. A 403 (a refused
# scope) never walks: a walk does not bring the scope back.
POLL_REFUSALS_BEFORE_WALK = 2
_SETTLED_POLL_ANSWERS = frozenset({400, 404, 410})
# Runs in a row that ended without reading all of Box, with no notice of their own, before the admin is told.
INCOMPLETE_RUNS_BEFORE_NOTICE = 3
_PLAIN_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# The caller refusals (``CALLER_REFUSALS``) that are the app's own, whoever it acts as.
_APP_REFUSALS = frozenset({"cors_origin_not_whitelisted", "insufficient_scope", "rate_limit_exceeded"})
_NOBODY_TO_FETCH_AS = (
    "Box gave this file to nobody PipesHub may ask. It may have been deleted, or its owner's Box account may be switched "
    "off, belong to another company, or be closed to the app."
)
# Accounts asked at most, once Box refused one, to tell its own trouble from the app's (``_another_account_reads``).
OTHERS_ASKED = 10
# The people a stored record names (its owner, whom the hide step finds it by, among them). A record read back from the
# store does not carry them, so one written again says it does not know them, and they stay.
_STORED_PEOPLE = (EntityRelations.OWNED_BY.value, EntityRelations.AUTHORED_BY.value, EntityRelations.LAST_MODIFIED_BY.value)
# A record's own links: whose it is, and who reads it. Not its place in the tree, which the processor gives again to all it
# finds under a folder that changes drives.
_LINKS = (
    EdgeSpec(CollectionNames.BELONGS_TO.value, "out"), EdgeSpec(CollectionNames.INHERIT_PERMISSIONS.value, "out"),
    EdgeSpec(CollectionNames.ENTITY_RELATIONS.value, "out"), EdgeSpec(CollectionNames.PERMISSION.value, "in"),
)
_CONTENT_REFUSED = ("Box refuses the app's reads of files and folders, so changes made in Box are not applied until it "
                    "allows them. Check in the Box Developer Console that the app may read all files and folders and act "
                    "as users, in the Box Admin Console that it is still authorized, and that Box accepts calls from "
                    "this network")


class BoxSyncIncompleteError(SyncIncompleteError, IncompleteSyncError):
    """Box refuses the app what no sync can do without (a whole list, or all content), and only an admin can end that.
    Raised once the rest of the run is done: the run fails and its owner is told why (``SyncIncompleteError``), and a full
    sync unlinks only what its complete reads saw gone (``IncompleteSyncError``)."""


def _ids(ids: Collection[str]) -> str:
    """The first few of these Box ids, for a notice, and how many more there are."""
    shown = sorted(ids, key=lambda i: (len(i), i))
    return ", ".join(shown[:5]) + (f" and {len(shown) - 5} more" if len(shown) > 5 else "")


def _box_answer(response: object) -> str:
    """Box's status and, when it is a plain word, its error code: never Box's text, which can name people."""
    status = getattr(response, "status", None)
    code = getattr(response, "code", None)
    said = f"HTTP {status}" if isinstance(status, int) else "no answer"
    if isinstance(code, str) and _PLAIN_CODE.match(code):
        said += f", Box code {code}"
    return said


def _reports_a_run_of_its_own(
    run: Callable[["BoxConnector"], Awaitable[None]],
) -> Callable[["BoxConnector"], Awaitable[None]]:
    """``reports_failed_sync`` for a sync method that ``run_sync`` calls too: inside that run, it is that run's to report."""
    reported = reports_failed_sync("Box")(run)

    @wraps(run)
    async def either(self: "BoxConnector") -> None:
        await (run if self._in_a_sync() else reported)(self)

    return either


# Helper functions
async def _keep_service_account_id(
    config_service: ConfigurationService, path: str, app: dict[str, str], user_id: str,
) -> None:
    """Keep the app's own Box id for the next run. A store that cannot keep it logs that itself; that run then asks
    Box again."""
    kept = {**app, "userId": user_id}
    with suppress(ConnectionError):  # the store logs it; the next run asks Box again
        await config_service.update_config(path, lambda _current: kept, keep_in_cache=False)


def box_person(user: dict | None) -> SourcePerson | None:
    """A Box mini user ({id, name, login}) as a SourcePerson; None for none or the anonymous user."""
    if not user:
        return None
    source_id = str(user.get('id') or '') or None
    email = user.get('login') or None
    if not source_id and not email:
        return None
    return SourcePerson(
        source_id=source_id,
        email=email,
        display_name=user.get('name') or None,
        is_service_account=bool(email and email.lower().endswith(_BOX_APP_LOGIN_DOMAIN)),
    )


# Stored folders above a record are followed this far at most: a loop in stored parents ends there, not placed.
_MAX_DEPTH = 256
SCOPE_HELD_ITEM = "box_scope_not_found"


class _Placement:
    """Stored records placed for the shared removal helper and the reindex check (``folder_id_scope``).

    A record this run read afresh is placed where it was found (``seen``), and so is everything stored under it: a
    move leaves stored parents stale, and Box moves a folder with its contents. Otherwise by its stored parents. A
    chain that leaves what is stored is completed by one read of its topmost stored record as its owner (``reads``),
    whose path holds every folder above it; without that read the record cannot be placed. Its owner is the one a
    fresh read of it or of a folder above it named (Box content belongs to the owner of the tree it is in), else the
    owner of the drive it is stored in, else (no drive) whether its stored owner is one the filter names. Lookups are
    kept for one pass.
    """

    def __init__(
        self, connector: "BoxConnector", *, reads: bool, seen: dict[str, tuple[Ancestry | None, dict | None]],
        no_drive_unsure: bool = False,
    ) -> None:
        self.c = connector
        self.reads = reads
        # The reindex check: a record with no drive that no owner the In filter names is found to own is unsure, not
        # outside. A platform unlink takes every edge of what a full sync did not see, the stored owner among them, so
        # such a record may be a kept owner's; the reindex then neither queues nor removes it. The removal keeps the
        # stricter rule, so its whole pass can complete.
        self.no_drive_unsure = no_drive_unsure
        self.seen = seen
        self.stored: dict[str, Record | None] = {}
        self.paths: dict[str, tuple[str, ...] | None] = {}
        self.logins: dict[str, str] = {**connector._owner_logins, **connector._box_logins}
        self.owned: set[str] | None = None
        # A Box ID the owner filter names whose login is not known: a record with no drive may be that owner's.
        self.unmatched = False

    async def _record(self, external_id: str) -> Record | None:
        if external_id not in self.stored:
            self.stored[external_id] = await self.c.data_entities_processor.get_record_by_external_id(
                self.c.connector_id, external_id,
            )
        return self.stored[external_id]

    async def _owner_path(self, record: Record) -> tuple[str, ...] | None:
        """The folders above a stored record, nearest first, as its owner (its drive) reads them; None when that read
        cannot be made or failed."""
        if record.external_record_id in self.paths:
            return self.paths[record.external_record_id]
        path = None
        owner = record.external_record_group_id
        if self.reads and owner and self.c.data_source is not None and self.c._may_act_as(owner):
            view = self.c.data_source.for_user(owner)
            if record.mime_type == MimeTypes.FOLDER.value:
                response = await view.folders_get_folder_by_id(record.external_record_id, fields=ITEM_FIELDS)
            else:
                response = await view.files_get_file_by_id(record.external_record_id, fields=ITEM_FIELDS)
            entry = self.c._to_dict(response.data) if response.success else {}
            if str((entry.get('owned_by') or {}).get('id') or '') == owner and entry.get('item_status') != 'trashed':
                path = owner_view_place(entry).parents
        self.paths[record.external_record_id] = path
        return path

    async def place(self, record: Record) -> tuple[Ancestry | None, tuple[str, ...] | None]:
        """(Where it sits among the folders, or None; the keys of its owner from a fresh read, or None)."""
        own = record.external_record_id if record.mime_type == MimeTypes.FOLDER.value else None
        parents: list[str] = []
        owner: tuple[str, ...] | None = None
        node = record
        while True:
            seen_place, owned_by = self.seen.get(node.external_record_id, (None, None))
            if owner is None and owned_by:
                owner = owner_keys(owned_by)
            if seen_place is not None:
                return Ancestry(own, (*parents, *seen_place.parents), seen_place.complete), owner
            parent_id = node.parent_external_record_id
            if not parent_id:
                return Ancestry(own, tuple(parents), True), owner
            if parent_id in parents or len(parents) >= _MAX_DEPTH:
                return None, owner
            parents.append(parent_id)
            parent = await self._record(parent_id)
            if parent is None:
                above = await self._owner_path(node)
                return (Ancestry(own, (*parents[:-1], *above), True) if above is not None else None), owner
            node = parent

    async def folders(self, records: list[Record]) -> dict[str, Ancestry | None]:
        return {record.id: (await self.place(record))[0] for record in records}

    async def owner_of(self, record: Record, scope: FolderIdScope) -> tuple[str, ...] | None:
        _, keys = await self.place(record)
        return keys if keys is not None else await self._stored_owner(record, scope)

    async def owners(self, records: list[Record], scope: FolderIdScope) -> dict[str, Ancestry | None]:
        """Each record's owner keys, as the parents of an owner scope's placement (``scope.BoxScope``)."""
        placed: dict[str, Ancestry | None] = {}
        for record in records:
            own = record.external_record_id if record.mime_type == MimeTypes.FOLDER.value else None
            keys = await self.owner_of(record, scope)
            placed[record.id] = Ancestry(own, keys, True) if keys is not None else None
        return placed

    async def check(self, record: Record, scope: BoxScope) -> Check:
        """Both filters' answer for a stored record."""
        place, _ = await self.place(record)
        keys = None if scope.owners.is_everything else await self.owner_of(record, scope.owners)
        return scope.decide(scope.owner_outcome(keys), place)

    async def _login_of(self, box_id: str) -> str:
        """The login of a Box account, '' when not known: this run's user list, what runs learned, else the stored user."""
        if box_id not in self.logins:
            user = await self.c.data_entities_processor.get_user_by_source_id(box_id, self.c.connector_id)
            self.logins[box_id] = (user.email or "").lower() if user is not None else ""
        return self.logins[box_id]

    async def _stored_owner(self, record: Record, scope: FolderIdScope) -> tuple[str, ...] | None:
        """A stored record's owner keys, or None when what is stored cannot tell. A record in a drive is that account's.
        One with no drive (content of an owner outside the enterprise, or of an account that cannot sign in) is matched
        by its stored owner's login against the owners the filter names: a match is theirs, and no match rules them
        out only when every Box ID the filter names has a known login. Unsure matters only under In, where an owner
        wrongly ruled out is removed; under Not in an owner that cannot be matched is kept, as one the filter does not
        name, so the whole pass is not left to run again on every run."""
        owner = record.external_record_group_id
        if owner:
            login = await self._login_of(owner)
            if login:
                return (f"id:{owner}", f"login:{login}")
            unsure = not scope.exclude and any(k.startswith("login:") for k in scope.folder_ids)
            return None if unsure else (f"id:{owner}",)
        if self.owned is None:
            logins = {k.removeprefix("login:") for k in scope.folder_ids if k.startswith("login:")}
            ids = sorted(k.removeprefix("id:") for k in scope.folder_ids if k.startswith("id:"))
            for box_id in ids:
                login = await self._login_of(box_id)
                if login:
                    logins.add(login)
                else:
                    self.unmatched = True
            rows = await self.c.data_entities_processor.get_records_owned_by(self.c.connector_id, sorted(logins), ids)
            self.owned = {str(r.get("externalRecordId")) for r in rows if r.get("externalRecordId")}
        if record.external_record_id in self.owned:
            return tuple(sorted(scope.folder_ids))
        return None if (self.unmatched or self.no_drive_unsure) and not scope.exclude else ()


def get_parent_path_from_path(path: str) -> Optional[str]:
    """Extracts the parent path from a file/folder path."""
    if not path or path == "/" or "/" not in path.lstrip("/"):
        return None
    parent_path = "/".join(path.strip("/").split("/")[:-1])
    return f"/{parent_path}" if parent_path else "/"


def get_file_extension(filename: str) -> Optional[str]:
    """Extracts the extension from a filename."""
    if "." in filename:
        parts = filename.split(".")
        if len(parts) > 1:
            return parts[-1].lower()
    return None


def get_mimetype_enum_for_box(entry_type: str, filename: str = None) -> MimeTypes:
    """
    Determines the correct MimeTypes enum member for a Box entry.

    Args:
        entry_type: Type of Box entry ('file' or 'folder')
        filename: Name of the file (for MIME type guessing)

    Returns:
        The corresponding MimeTypes enum member.
    """
    if entry_type == 'folder':
        return MimeTypes.FOLDER

    if entry_type == 'file' and filename:
        mime_type_str, _ = mimetypes.guess_type(filename)
        if mime_type_str:
            try:
                return MimeTypes(mime_type_str)
            except ValueError:
                return MimeTypes.BIN

    return MimeTypes.BIN


@ConnectorBuilder("Box")\
    .in_group("Cloud Storage")\
    .with_description("Sync files and folders from Box")\
    .with_categories(["Storage"])\
    .with_scopes([ConnectorScope.TEAM])\
    .with_auth([
        AuthBuilder.type(AuthType.API_TOKEN).fields([
                AuthField(
                    name="clientId",
                    display_name="Application (Client) ID",
                    placeholder="Enter your Box Developer Console Application (Client) ID",
                    description="The Application (Client) ID from Box Developer Console"
                ),
                AuthField(
                    name="clientSecret",
                    display_name="Client Secret",
                    placeholder="Enter your Box Developer Console Client Secret",
                    description="The Client Secret from Box Developer Console",
                    field_type="PASSWORD",
                    is_secret=True
                ),
                AuthField(
                    name="enterpriseId",
                    display_name="Box Enterprise ID",
                    placeholder="Enter your Box Enterprise ID",
                    description="The Enterprise ID from Box Developer Console"
                )
        ])
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.BOX.value))
        .with_realtime_support(True)
        .add_documentation_link(DocumentationLink(
            "Box App Setup",
            "https://developer.box.com/guides/authentication/",
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            'Pipeshub Documentation',
            'https://docs.pipeshub.com/connectors/box',
            'pipeshub'
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.FOLDER_IDS.value,
            display_name="Folders",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            description="Sync only these folders (In) or skip them (Not in). Search by name, or paste a folder ID or link.",
            option_source_type=OptionSourceType.DYNAMIC,
            allowed_operators=[FilterOperator.IN, FilterOperator.NOT_IN],
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.OWNER_IDS.value,
            display_name="Owners",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            description="Sync only content owned by these users (In) or skip it (Not in).",
            option_source_type=OptionSourceType.DYNAMIC,
            allowed_operators=[FilterOperator.IN, FilterOperator.NOT_IN],
        ))
        .add_filter_field(CommonFields.modified_date_filter("Filter files and folders by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter files and folders by creation date."))
        .add_filter_field(CommonFields.file_extension_filter())
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .with_webhook_config(True, ["FILE.UPLOADED", "FILE.DELETED", "FILE.MOVED", "FOLDER.CREATED", "COLLABORATION.CREATED", "COLLABORATION.ACCEPTED", "COLLABORATION.REMOVED"])
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_agent_support(False)
        .with_sync_support(True)
        .add_sync_custom_field(CommonFields.batch_size_field())
    )\
    .build_decorator()

class BoxConnector(BoxPermissionsMixin, FolderIdScoped, BaseConnector):
    """
    Connector for synchronizing data from a Box account.
    """

    # Box API constants
    BASE_URL = "https://api.box.com"
    TOKEN_ENDPOINT = "/oauth2/token"
    HTTP_OK = 200
    HTTP_NOT_FOUND = 404
    current_user_id: Optional[str] = None

    # Box only retains admin_logs_streaming events for 2 weeks. If last sync was longer ago, do full sync.
    BOX_EVENT_STREAM_RETENTION_DAYS = 14
    # Box calls in flight at once; the Box thread pool and its HTTP pool keep four more for the stream path.
    MAX_CONCURRENCY = 8

    # Cleared when part of Box could not be read, so the stream position is not moved past it:
    # a full sync then skips saving its anchor, and an incremental batch is held and retried.
    _read_so_far: bool = True
    # Event pages read in one incremental run (500 events each); the next run goes on from where this one stopped.
    MAX_EVENT_PAGES = 200
    # Share-history pages replayed in one full sync; the saved position lets the next one continue.
    SHARE_HISTORY_PAGES = 200
    # Sync-point key for where the share-history replay stopped.
    SHARE_HISTORY_KEY = "share_history_position"
    # Sync-point key for the owners of the folder filter's folders that a walk met. An excluded folder is not stored,
    # and Box names a folder's owner only to those who can see it, so the filter pickers read it as this owner.
    FOLDER_OWNERS_KEY = "folder_filter_owners"
    # Sync-point key for the owner the folder browser offered each folder from (it offers a folder only from the user
    # who owns it), and the owner a look among the users no walk reads found a chosen folder as. A run reads a chosen
    # folder not stored as that one owner instead of asking every such user. As with an owner hint, a folder whose owner
    # no walk reads waits for them, and the folder filter holds (``_held_for_owner``, ``_chosen_pending_owners``).
    BROWSED_OWNERS_KEY = "folder_filter_browsed_owners"
    # Box ids from the last user list read to the end that can sign in; each has a drive record group.
    _synced_box_user_ids: frozenset = frozenset()
    # False while this run's user list is partial, so an owner missing from it may still be ours.
    # _sync_users sets it at the start of every run; before any run there's no evidence of a gap.
    _user_list_complete: bool = True
    # Box answered the app itself with a 401 after a new token, so nothing else this run can be read. Set wherever a
    # failure is recorded; each run stops at its next step, tells the admin once, and fails (``run_sync``).
    _sign_in_refused: bool = False
    # Box refused the stored stream position in this run's incremental read: a walk follows in the same run.
    _stream_gap: bool = False
    # What this run left unread besides what ``_read_complete`` says (``_note_unread``): the event stream not read to its
    # end, a walk not finished, and the accounts whose own read was cut short, kept apart from the run's flag: those linked
    # anew (``_accounts_unread``), and those owed a read of their root (``_roots_unread``; ``_roots_unknown``: which, unread).
    _stream_unread: bool = False
    # Pages of the share history are left for a later run (``_replay_share_history``): the shares they name are not applied.
    _share_history_owed: bool = False
    _walk_unfinished: bool = False
    _accounts_unread: frozenset = frozenset()
    _roots_unread: frozenset = frozenset()
    _roots_unknown: bool = False
    _walk_reasons: frozenset = frozenset()
    _walk_after_gap: bool = False
    _seers_raised: bool = False
    # Nothing below is saved: each run reads it from the user list. Box ids this run never acts as: listed unable to
    # sign in, or refused As-User with a 401 that Box's status for the account confirmed.
    _cannot_sign_in_ids: frozenset = frozenset()
    # Active accounts Box would not let the app act as in this run (``_settle_refused_as_user``): not acted as again in it.
    _refused_ids: frozenset = frozenset()
    # Those it refused in an earlier run too, whose read is still owed (``EventReconciler.owe_account``).
    _known_refused: frozenset = frozenset()
    # Box refuses the app's reads of content in this run, whoever it acts as: nobody is acted as again in it.
    _app_refused: bool = False
    _unread_answer: object = None
    # The account the app last read as in this run: it speaks for the others when one is refused (``_another_account_reads``).
    _answered_as: str | None = None
    # Accounts this run's complete user list linked that were not linked before it.
    _newly_linked_ids: frozenset = frozenset()
    # Linked accounts absent from this run's complete list that keep their access until complete lists agree.
    _accounts_held: bool = False
    # This run's folder and owner filters; none until a run reads them.
    _scope: BoxScope = BoxScope()
    # What runs learned under the owner filter, as this run read it (``state.OwnerScopeState``).
    _owner_state: OwnerScopeState = OwnerScopeState()
    # Set while one of the filters' removals runs through the mixin's calls (``_removing``).
    _removal_placement: "_Placement | None" = None
    _removing_owners: bool = False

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
            BoxApp(connector_id=connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id=connector_id,
            scope=scope,
            created_by=created_by,
        )

        self.connector_name = Connectors.BOX
        self.connector_id = connector_id

        # Initialize sync point for tracking record changes
        def _create_sync_point(sync_data_point_type: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=sync_data_point_type,
                data_store_provider=self.data_store_provider
            )

        # Initialize sync points
        self.box_cursor_sync_point = _create_sync_point(SyncDataPointType.RECORDS)
        self.user_sync_point = _create_sync_point(SyncDataPointType.USERS)
        self.user_group_sync_point = _create_sync_point(SyncDataPointType.GROUPS)
        # Answers False once a run may make no more bulk calls; a walk stopped so resumes in a later run.
        self._walk_budget: Callable[[], bool] | None = None
        # Whether this run's walk read every root itself, to its end (a platform full sync unlinks only after one).
        self._walk_covered = True
        # Whether this full sync placed an item whose stored folder no listing of this run confirmed: that part of the
        # walk was not read, so the platform's unlink removes nothing.
        self._place_unknown = False
        # Box group id to its members' Box ids, from this run's group lists (a group not read is not here).
        self._group_members: dict[str, list[str]] = {}
        # This run's placement checks (``_place_what_the_run_could_not_vouch_for``): the stored folders whose grants a
        # re-read or a sweep could not vouch for, kept as stored; the run's walks; the items a walk is writing whose
        # stored place differs (``BoxWalk.arrivals``); and the moved records a platform full run's unlink is left to take.
        self._unvouched: set[str] = set()
        # The checkpoint of the walk this run started or resumed, for a run that ends before ``_finish_walk``.
        self._walk_checkpoint: Optional[WalkCheckpoint] = None
        self._walks_this_run: list[BoxWalk] = []
        # Owners whose root this run walked already, and whether that walk read everything; and the owner walks made.
        self._owner_walks: dict[str, bool] = {}
        self._owner_walks_made = 0
        # The Box calls this run's owner walks made (``OWNER_WALK_CALLS_PER_RUN``), and whether this run's full walk read
        # everything every PipesHub user sees.
        self._owner_walk_calls = 0
        self._full_walk_covered = False
        # When that walk began (an earlier run's start, when resumed), and the owners of the roots it skipped as finished
        # by an earlier run (None: not known).
        self._full_walk_started_at = 0
        self._owners_skipped: frozenset[str | None] = frozenset()
        self._arrived_at_write: set[str] = set()
        self._moved_left_to_unlink: list[RecordUpdate] = []
        # ``SweepAsks``: the stored counts, once read this run; what this run's sweeps asked about and Box
        # answered (shown, or a final answer), what failed, and what failed for the first time and was counted.
        self._asks: SweepAsks | None = None
        self._asks_answered: set[str] = set()
        self._asks_failed: set[str] = set()
        self._asks_new: set[str] = set()
        # Whether this run's own sweep ran (``_sweep_unreached``): only such a run counts or drops the ask counts.
        self._swept_this_run = False
        # Whether this run kept stored records from the unlink unread (``_keep_records``): their owner is not vouched for.
        self._kept_unread_this_run = False
        # Those its sweep kept because Box did not answer for them: a change that waits for one goes on waiting.
        self._unanswered: set[str] = set()
        # What the run tells its owner (``reports_failed_sync``): a refused sign-in, and the problems below.
        self.run_state = SyncRunState()
        # Set while a run whose outcome is reported is going, so a nested incremental run does not report it twice.
        self._reporting_run = False
        # Reads Box refused or failed that fail the run, and those only told, by cause: what the owner reads.
        self._run_failures: dict[str, str] = {}
        self._waits_told = False  # whether this run asked what waits for a full sync
        self._run_notes: dict[str, str] = {}
        # The causes whose only failure this run was a 429: the governor's notice tells those.
        self._throttled_causes: set[str] = set()
        # Why the last init() failed, in plain words for the "could not start" notice: never Box's text.
        self._init_failure: Optional[Exception] = None
        # This run found the poll's refusal streak clear, so it reads the store no more until a refusal.
        self._streak_cleared = False
        # This run's anchor, taken before it decides to walk, and Box's answer when it could not be taken.
        self._anchor_taken: Optional[Anchor] = None
        self._anchor_refusal: Optional[BoxResponse] = None

        self.data_source: Optional[BoxDataSource] = None
        self._executor: Optional[ThreadPoolExecutor] = None
        self.batch_size = 100
        self.max_concurrent_batches = 5
        # Admits every Box call of this connector in this process (governor.py); built by init().
        self.governor: Optional[RateGovernor] = None
        # Built on the first filter options call; it remembers whether Box refused enterprise search.
        self._pickers: Optional[BoxFilterPickers] = None
        # Folder filter folder ID -> its owner's Box ID, as walks met them (FOLDER_OWNERS_KEY); None until read.
        self._folder_owners: Optional[dict[str, str]] = None
        # Whether this process runs syncs, which in external sync mode makes it an executor (its share of the rate).
        self._runs_syncs = False
        self._governed = False
        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()
        # The chosen folders of the folder filter's In found this run, by folder ID: the Box id of their owner.
        self._chosen_folder_owners: dict[str, str] = {}
        # Chosen folders found this run whose owner the owner filter leaves out: they add nothing (by folder ID).
        self._chosen_left_out: set[str] = set()
        # The owner's login of each chosen folder found this run whose owner the owner filter keeps (by folder ID): one
        # with no active PipesHub account yet is told as waiting for them to sign in (``_pending_owner_folders``).
        self._chosen_owner_logins: dict[str, str] = {}
        # Who owns a chosen folder that is not stored, by folder ID: learned by earlier runs and by this run's walk.
        self._chosen_owner_hints: dict[str, str] = {}
        # The hints as this run read them, so its save writes only what it learned.
        self._chosen_owner_hints_read: dict[str, str] = {}
        # Chosen folders not found this run only because their owner has no active PipesHub account yet, however that
        # owner was learned (``_held_for_owner``), by folder ID: the owner's login. No walk writes them, so the folder
        # filter holds as for any folder not found, but the admin is told that they wait for their owner, never that
        # they were not found.
        self._chosen_pending_owners: dict[str, str] = {}
        # Whether one of them was held while the active PipesHub users could not be read: what was told then stands.
        self._chosen_pending_unknown = False
        # The chosen folders a read this run found in the trash: a settled answer, which no earlier note outlasts.
        self._chosen_trashed: set[str] = set()
        # The chosen folders that are stored and whose owner Box refused when this run looked for them, and that owner:
        # missing for now, but not searched for in anybody else's folders (``BoxWalk._take``).
        self._chosen_refused: dict[str, str] = {}
        # The browsed owners as this run read them (``BROWSED_OWNERS_KEY``); None until read.
        self._browsed_owners: dict[str, str] | None = None
        # One read-merge-write of the browsed owners at a time in this process.
        self._browsed_owners_lock = asyncio.Lock()
        # One read-merge-write of the owner hints at a time in this process: a picker's and a run's would drop each
        # other's entries.
        self._owner_hints_lock = asyncio.Lock()
        # Owners Box hides from their collaborators (inactive, not kept available): Box id to login, from the user list.
        self._hidden_owners: dict[str, str] = {}
        # This run's linked accounts that can sign in, by Box id: the owners a walk may act as.
        self._linked_users: dict[str, AppUser] = {}
        # What a platform full run's re-read did not write because Box moved it (``_keep_stored_place``).
        self._unplaced: list[RecordUpdate] = []
        # Accounts linked before this run's complete user list that can sign in: Box id to their user nodes (a login change
        # can leave two).
        self._linked_before: dict[str, set[str]] = {}
        # Owners this run found unable to sign in after the list, by a 401 and their status: Box id to login.
        self._hidden_this_run: dict[str, str] = {}
        # Whether the owner was told of the hold, when the KV store refused that note: it stands in for the stored one.
        self._hold_told_unsaved: bool | None = None
        # One sync at a time per connector: runs share the read flag and the cursor.
        self._sync_lock = asyncio.Lock()
        self._sync_owner: asyncio.Task | None = None
        # Items this run read afresh: where it found each (None: not known) and its owner. The removal helper places
        # them by that rather than by what is stored, which a move leaves stale.
        self._seen: dict[str, tuple[Ancestry | None, dict | None]] = {}
        # Stored records this run met out of scope: the removal helper looks at them, and at what is stored under them.
        self._candidates: set[str] = set()
        # Stored files this run met that the file type or date filter now leaves out (``_remove_filtered_files``).
        self._filtered_files: set[str] = set()
        # Folders a walk of this run was shown and Box then would not list, or that it did not list to the end and no later
        # walk comes back to (``_owe_what_box_refused``): the owner of each and, when that one cannot be asked, who sees it.
        self._refused_listings: dict[str, tuple[str, list[str]]] = {}
        # Who could not be asked where something lies that a walk of this run met (``BoxWalk._kept_place``).
        self._places_missed: set[str] = set()
        # An owner outside PipesHub whom Box refused may be asked again: a full walk is owed (``_save_stream_position``).
        self._walk_again = False
        self._in_pipeshub: set[str] | None = None
        # Box id to login, for the Box IDs the owner filter names: learned by runs (kept in KV) and by this one.
        self._owner_logins: dict[str, str] = {}
        # (item, owner) pairs whose owner read failed this run (``_owner_view``).
        self._owner_view_failed: set[tuple[str, str]] = set()
        # (owner, item) to the walk's owner read of it this run, failed ones included (``BoxWalk._owner_read``).
        self._owner_reads: dict[tuple[str, str], tuple[dict | None, list[str] | None, bool]] = {}
        # (account, item) to a successful read of it as that account by a walk this run (``_read_as``).
        self._item_reads: dict[tuple[str, str], BoxResponse] = {}
        # Box id to login, from this run's complete user list.
        self._box_logins: dict[str, str] = {}
        # This run's complete user list, to find the owners an owner filter names.
        self._listed_users: list[dict] = []
        # The end dates of the shares this connector read, and this run's hand-over of those that passed.
        self._expiries = ExpirySchedule(self)
        # Items read again for replayed history this run, by every reconciler (``REPLAY_READS_PER_RUN``).
        self._replay_reads = 0
        # The share-history catch-up (``_catch_up_share_history``): its state as this run read it, and whether it is
        # done (then it is not read again).
        self._catch_up: Optional[dict] = None
        self._catch_up_done = False
        # Box did not give this run a page of the catch-up: it ends counted as incomplete (``_report_end_dates``).
        self._catch_up_page_failed = False

    @asynccontextmanager
    async def _one_sync_at_a_time(self) -> AsyncGenerator[None, None]:
        # A task that already holds the lock goes straight in.
        if self._in_a_sync():
            yield
            return
        async with self._sync_lock:
            self._sync_owner = asyncio.current_task()
            try:
                yield
            finally:
                self._sync_owner = None

    def _in_a_sync(self) -> bool:
        """Whether this task runs a sync of this connector already: run_sync calls run_incremental_sync."""
        task = asyncio.current_task()
        return task is not None and self._sync_owner is task

    @property
    def _read_complete(self) -> bool:
        """Whether all that was needed so far was read. Never in a run in which Box refuses the app: much of a run keeps a
        flag of its own (each mark, restore and root) and puts the run's back after, and none may put back "complete"
        then, or a full sync would unlink everything nobody could be asked about."""
        return self._read_so_far and not self._app_refused

    @_read_complete.setter
    def _read_complete(self, value: bool) -> None:
        self._read_so_far = value

    async def init(self) -> bool:
        """Initializes the Box client using CCG authentication. On failure ``_init_failure`` says why, in plain words."""
        self._init_failure = None
        config = await self.config_service.get_config(
            f"/services/connectors/{self.connector_id}/config"
        )
        if not config:
            self.logger.error("Box configuration not found.")
            self._init_failure = RuntimeError("its configuration is missing")
            return False

        auth_config = config.get("auth")
        if not auth_config:
            self.logger.error("Box auth configuration not found.")
            self._init_failure = RuntimeError("its sign-in settings are missing")
            return False

        client_id = auth_config.get("clientId")
        client_secret = auth_config.get("clientSecret")
        enterprise_id = auth_config.get("enterpriseId")

        if not client_id or not client_secret or not enterprise_id:
            self.logger.error("Box client_id, client_secret, or enterprise_id not found in configuration.")
            self._init_failure = RuntimeError("its sign-in settings are incomplete")
            return False

        try:
            settings = GovernorSettings.from_sync_config(config.get("sync"))
            self._govern(settings)
            workers = settings.max_concurrency + 4
            if self._executor is None:
                # Box's own threads: a throttled Box never holds the event loop's default pool other work uses.
                self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"box-{self.connector_id}")
            config_obj = BoxCCGConfig(
                client_id=client_id,
                client_secret=client_secret,
                enterprise_id=enterprise_id,
                pool_size=workers,
            )
            client = await BoxClient.build_with_config(config_obj)
            await client.get_client().create_client()
            if self.data_source is not None:
                self.data_source.close()
            # The service account is one app's in one enterprise, so its id is kept for those two. What keeps it holds
            # no reference to the connector: a connector dropped without cleanup() must still free Box's threads.
            app = {"clientId": client_id, "enterpriseId": enterprise_id}
            self.data_source = BoxDataSource(
                client,
                self._executor,
                service_account_id=await self._kept_service_account_id(app),
                keep_service_account_id=partial(
                    _keep_service_account_id, self.config_service, self._service_account_path(), app,
                ),
                governor=self.governor,
                judge_refusals=True,
            )

            self.logger.info("box.init.done")
            forget_notices(self, INIT_FAILED)
            return True
        except Exception as e:
            # Without its text: the SDK's error can quote the request, the client secret among it.
            error_class.log_failure(self.logger, "box.init.failed", e, include_error_text=False)
            self._init_failure = self._plain_init_failure(e)
            return False

    @staticmethod
    def _plain_init_failure(error: Exception) -> Exception:
        if isinstance(error, SignInRefused):
            return ReconnectRequiredError(_SIGN_IN_REFUSED)
        status = getattr(error, "status", None)
        if not isinstance(status, int):
            status = getattr(getattr(error, "response_info", None), "status_code", None)
        said = f", HTTP {status}" if isinstance(status, int) else ""
        return RuntimeError(f"Box client could not be set up ({type(error).__name__}{said})")

    async def on_background_init_failed(self, error: Optional[Exception]) -> None:
        """init() keeps its own reason: it returns False rather than raise, so ``error`` is None then."""
        await notify_init_failed(self, "Box", self._init_failure or error)

    def _govern(self, settings: GovernorSettings) -> None:
        """This process's governor for the connector (``governor_for``), with the settings init() read. The walk asks it
        whether bulk calls are left this month."""
        governor, built = governor_for(self.config_service, self.connector_id, lambda: RateGovernor.from_settings(
            settings, share=self._process_share(), default_class=CallClass.INCREMENTAL,
            ledger=BudgetLedger(self.config_service, self.connector_id, process_identity()), logger=self.logger,
        ))
        if not built:
            governor.reconfigure(settings)
            governor.set_share(self._process_share())
        # The newest connector built for this connector sends the notices.
        governor.notify = _weakly(self._budget_notice)
        self.governor = governor
        self._walk_budget = governor.bulk_allowed

    def _process_share(self) -> float:
        from app.edition_services import max_connector_workers, sync_executor_enabled

        return process_share(
            external_sync=sync_executor_enabled(), runs_syncs=self._runs_syncs, workers=max_connector_workers(),
        )

    async def _reload_governor_settings(self) -> None:
        """A rate or cap an admin changed since init() applies from this run on."""
        try:
            config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")
        except Exception as e:
            error_class.log_failure(self.logger, "box.governor.settings_read_failed", e, include_error_text=False)
            return
        if isinstance(config, dict) and self.governor is not None:
            self.governor.reconfigure(GovernorSettings.from_sync_config(config.get("sync")))

    @asynccontextmanager
    async def _governed_run(self) -> AsyncGenerator[None, None]:
        """A sync run's Box calls are INCREMENTAL unless a walk or a reindex says otherwise. At its start the other
        processes' counts are read and what the cap held back is queued again; at its end the counts are written."""
        governor = self.governor
        if self._governed or governor is None:
            yield
            return
        self._governed = True
        try:
            self._runs_syncs = True
            governor.set_share(self._process_share())
            await self._reload_governor_settings()
            await governor.refresh()
            with call_class(CallClass.INCREMENTAL):
                await self._requeue_after_cap()
                yield
        finally:
            self._governed = False
            try:
                await governor.flush()
            except Exception as e:
                error_class.log_failure(self.logger, "box.governor.flush_failed", e, include_error_text=False)
            self._note_bulk_cap()

    def _note_bulk_cap(self) -> None:
        """The card says while the bulk cap holds walks and indexing back, and stops saying it once they go on."""
        if self.governor is None:
            return
        if not self.governor.bulk_allowed():
            replace_action_item(self, BULK_CAP_ITEM, ActionItem(
                code=BULK_CAP_ITEM,
                title="Box's monthly bulk call cap is reached",
                message=("Walking Box, reindexing and indexing new files wait until next month or until an admin "
                         "raises 'Monthly bulk call cap'. Changes, removed access and previews go on."),
            ))
        elif any(item.code == BULK_CAP_ITEM for item in getattr(self, "last_action_items", None) or []):
            replace_action_item(self, BULK_CAP_ITEM, None)

    async def _budget_notice(self, kind: str, level: int, used: int, limit: int) -> None:
        if kind in ("throttled", "failing"):
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title(
                    "Box is rate limiting the sync" if kind == "throttled" else "Box is failing, so the sync slowed down"
                ),
                message=(
                    "Box kept answering that too many calls were made, so the sync waits and goes slower; what it "
                    "could not read is read by a later sync. If this keeps happening, lower the sync's call rate or "
                    "check what else uses the same Box app." if kind == "throttled" else
                    "Most of Box's recent answers were server errors, so the sync paused part of its work and goes "
                    "slower until Box answers again. Nothing needs to be done unless it keeps happening."
                ),
            )
            return
        if kind == "bulk":
            title = (f"{self.display_name}: monthly bulk call cap reached" if level >= 100
                     else f"{self.display_name}: {level}% of the monthly bulk call cap used")
            message = (f"PipesHub has spent {used:,} of the {limit:,} Box API calls it may use this month to walk Box, "
                       "reindex and index files. At the cap those wait until next month or until an admin raises "
                       "'Monthly bulk call cap'; changes, removed access and previews go on.")
        else:
            title = f"{self.display_name}: {level}% of the monthly Box call allowance used"
            message = (f"PipesHub has made {used:,} Box API calls this month, {level}% of the {limit:,} set as the "
                       "plan's allowance ('Monthly call allowance'). Nothing is stopped by this notice.")
        await self.notify(
            type=NotificationType.CONNECTOR_WARNING,
            severity=NotificationSeverity.ERROR if kind == "bulk" and level >= 100 else NotificationSeverity.WARNING,
            title=title,
            message=message,
        )

    async def _requeue_after_cap(self) -> None:
        """The cap held index fetches back (429, Retry-After an hour), and the platform fails a record that waited a day
        with nothing of its connector indexed, as happens at the cap. Once bulk calls are left again, those records are
        queued again, and their fetches go as BULK_INDEX."""
        governor = self.governor
        ledger = governor.ledger if governor is not None else None
        if ledger is None:
            return
        try:
            since = await ledger.capped_since()
        except Exception as e:
            error_class.log_failure(self.logger, "box.governor.cap_state_read_failed", e, include_error_text=False)
            return
        if since is None or not governor.bulk_allowed():
            return
        requeued, after_key, complete = 0, None, True
        try:
            while True:
                batch = await self.data_entities_processor.get_records_by_status(
                    self.connector_id, [ProgressStatus.FAILED.value], limit=REQUEUE_PAGE, after_key=after_key,
                )
                held = [r for r in batch if gave_up_on_rate_limit(r.reason)]
                if held:
                    acked = await self.data_entities_processor.reindex_existing_records(held)
                    requeued += len(acked or [])
                    complete = complete and len(acked or []) == len(held)
                if len(batch) < REQUEUE_PAGE:
                    break
                after_key = batch[-1].id
            if complete:
                await ledger.clear_capped()
        except Exception as e:
            # The state stays: the next run queues them again.
            error_class.log_failure(self.logger, "box.governor.requeue_failed", e, include_error_text=False)
            return
        self.logger.info("box.governor.requeued_after_cap", extra={"records": requeued, "complete": complete})

    def _service_account_path(self) -> str:
        """Where the app's own Box user id is kept, so a new connector need not spend a call of the app's allowance
        asking Box for it: an external executor builds one for every run, and so does a restart, a change of
        credentials or filters, or the cache dropping it."""
        return f"/services/connectors/{self.connector_id}/box_service_account"

    async def _kept_service_account_id(self, app: dict[str, str]) -> Optional[str]:
        """The id a run kept for this app, or None and Box is asked: none kept, another app's, or the store unread.

        A store that cannot be read counts as nothing kept, the one place an outage reads as an absence here: it costs
        one more question to Box, never a call under the wrong identity.
        """
        kept = await self.config_service.get_config(self._service_account_path(), use_cache=False, keep_in_cache=False)
        if not isinstance(kept, dict) or any(kept.get(name) != value for name, value in app.items()):
            return None
        user_id = kept.get("userId")
        return user_id if isinstance(user_id, str) and user_id.strip() else None

    @staticmethod
    def _is_final_answer(error: object) -> bool:
        """A 404, or a 403 about the item, is Box's settled answer; anything else, a 403 about who asked among them
        (``BoxResponse.about_caller``), may succeed on a later try."""
        return isinstance(error, BoxResponse) and error.status in (403, 404) and not error.about_caller

    @staticmethod
    def _refused_as_user(error: object) -> bool:
        """Box would not let the app act as this account: a 401 to a call made As-User while the app's own token was good
        (``IdentityUnusable``), or a refusal about the caller (``BoxResponse.about_caller``). Whose trouble it is,
        ``_settle_refused_as_user`` finds out. The app's own refused sign-in is not this."""
        return isinstance(error, BoxResponse) and (error.about_caller or (error.status == 401 and error.identity_unusable))

    def _may_act_as(self, box_user_id: str | None) -> bool:
        return (not self._app_refused and box_user_id != NO_DRIVE and box_user_id not in self._cannot_sign_in_ids
                and box_user_id not in self._refused_ids)

    def _asks_where(self) -> bool:
        """One more ask about an item whose new place is not known: False once the run made ``MOVED_ASKS_PER_RUN``."""
        self._moved_asks += 1
        return self._moved_asks <= MOVED_ASKS_PER_RUN

    def full_sync_coverage(self) -> FullSyncCoverage:
        """Incomplete when part of Box went unread for a reason other than Box's settled answer, when the walk left
        roots to another run (stopped, or resumed past roots an earlier run walked), or when it placed an item whose
        stored folder no listing of this run confirmed (``_place_unknown``), so the platform unlinks nothing this run
        did not see: that content may still be in Box. A record whose sweep ask failed is noted as kept instead, so the
        unlink leaves it alone and still removes the rest; so is what only an account Box would not let the app act as
        can read (``_keep_for_refused_accounts``). What the filters leave out is a settled answer. While an owner
        the In filter names is not found (held), the walk reads through what that filter leaves out and writes again
        what is stored of it (``Check.walk_through``), so the unlink takes only what Box took away, as with no filter."""
        return FullSyncCoverage(
            complete=self._read_complete and self._walk_covered and not self._place_unknown,
            read_failed=not self._read_complete,
        )

    @property
    def _attributes(self) -> BoxAttributes:
        """This connector's record attributes: item fields and metadata template fields (``attributes.py``)."""
        attributes = self.__dict__.get('_box_attributes')
        if attributes is None:
            attributes = self.__dict__['_box_attributes'] = BoxAttributes(self)
        return attributes

    def listing_fields(self) -> str:
        """What a listing asks for: the item's fields and the ones this run's record attributes read."""
        return ','.join([item_fields(), *self._attributes.listing_fields()])

    @property
    def _walk_state(self) -> WalkState:
        return WalkState(self.logger, self.box_cursor_sync_point, self.config_service, self.connector_id)

    @staticmethod
    def _is_sign_in_refusal(error: object) -> bool:
        """Box answered 401 to the app itself, even with a new token, not to a user it could not act as."""
        return isinstance(error, BoxResponse) and error.status == 401 and not error.identity_unusable

    def _mark_read_incomplete(self, error: object) -> None:
        if self._is_sign_in_refusal(error):
            self._sign_in_refused = True
        if not self._is_final_answer(error):
            self._read_complete = False
            if getattr(self._unread_answer, "status", None) in (None, 429):
                # Told by ``_tell_what_a_full_sync_lost``: anything but a 429, which has a notice of its own, says more.
                self._unread_answer = error

    def _start_run(self) -> None:
        """What a run learned about Box's answers is its own. The platform keeps one connector across runs (unless an
        external executor runs each sync), so it is cleared at every run's start."""
        self._sign_in_refused = False
        self._attributes.reset()
        # Coverage is the full path's to set: a run that does not take it (an incremental run, a platform full sync
        # whose preparation failed and so kept the cursor) never reads complete from an earlier run's values.
        self._walk_covered, self._place_unknown = False, False
        self._unvouched, self._walks_this_run, self._arrived_at_write, self._moved_left_to_unlink = set(), [], set(), []
        self._asks, self._asks_answered, self._asks_failed, self._asks_new = None, set(), set(), set()
        self._swept_this_run = False
        self._walk_checkpoint = None
        self._kept_unread_this_run = False
        # Box refused the stored stream position in this run's incremental read: a walk follows in the same run.
        self._stream_gap = False
        self._stream_unread, self._walk_unfinished, self._roots_unknown = False, False, False
        self._share_history_owed = False
        self._accounts_unread, self._roots_unread = frozenset(), frozenset()
        self._anchor_taken, self._anchor_refusal = None, None
        self._streak_cleared = False
        self._owner_walks, self._owner_walks_made = {}, 0
        self._owner_walk_calls, self._full_walk_covered = 0, False
        self._full_walk_started_at, self._owners_skipped = 0, frozenset()
        # An event owed a user's root a read (a group joined, a share of something not stored): read in this run.
        self._seers_raised = False
        self._seen = {}
        self._candidates = set()
        self._filtered_files = set()
        self._app_refused, self._refused_listings, self._answered_as = False, {}, None
        self._places_missed, self._walk_again, self._in_pipeshub = set(), False, None
        # Not only when the user list is read: the chosen folders are looked for before that.
        self._refused_ids = frozenset()
        # The first answer of Box this run took as no answer (``_mark_read_incomplete``).
        self._unread_answer = None
        self._owner_view_failed = set()
        self._owner_reads = {}
        self._item_reads = {}
        # The scope the mixin's coverage rule reads is this run's, never one an earlier run passed to a removal.
        self._folder_scope_used = None
        self._expiries.start_run()
        self._replay_reads, self._catch_up, self._catch_up_page_failed = 0, None, False
        self._moved_asks = 0
        if self.data_source is not None:
            self.data_source.start_run()

    def _note_unread(self) -> None:
        """At a run's end, count what it left unread, so it ends ``partial`` whichever path it took: the platform asks
        ``full_sync_coverage`` only of its own full syncs. One changed item Box would not return is not counted: its mark
        is kept and read again. Nothing counted here is lost: the stream position, the walk or the account stays owed.
        What the owner is told of (``_end_run_honestly``) counts as well."""
        run_unread = (
            not self._read_complete or self._sign_in_refused or self._stream_unread or self._walk_unfinished
            or self._share_history_owed
            or self._roots_unknown
            or bool(self._run_failures or self._run_notes)
        )
        note_unread_parts(int(run_unread) + len(self._accounts_unread | self._roots_unread))

    async def _stopped_by_refused_sign_in(self) -> bool:
        """True, after the one reconnect notice, once Box has refused the app's sign-in in this run."""
        if not self._sign_in_refused:
            return False
        await self._tell_to_reconnect()
        return True

    async def _tell_to_reconnect(self) -> None:
        """The run ends failed (``ReconnectRequiredError``) and ``reports_failed_sync`` sends the one reconnect notice."""
        if self.run_state.rejected is None:
            self.logger.warning("Box sync stopped: Box refused the app's sign-in, even with a new token")
        self.run_state.reject(_SIGN_IN_REFUSED)

    def _refused_scope(self, cause: str, response: object, scope: str, what: str, *, fails: bool) -> None:
        """Box answered 403 to the app for a whole list it needs: the app lacks ``scope`` or is not authorized. The owner
        is told which scope to turn on; ``fails`` ends the run failed, as no sync can do without that list and only an admin
        can bring it back."""
        text = (f"In the Box Developer Console, turn on the app's '{scope}' scope, {_REAUTHORIZE} "
                f"Box refused {what} ({_box_answer(response)}).")
        (self._run_failures if fails else self._run_notes).setdefault(cause, text)

    def _failed_read(self, cause: str, response: object, text: str) -> None:
        """A read the run needed failed for a reason that may pass: the run ends partial and says so. A 429 that outlasted
        the governor's patience is told by the governor's notice instead (``_end_run_honestly``)."""
        if getattr(response, "status", None) == 429 and cause not in self._run_failures:
            self._throttled_causes.add(cause)
        self._run_failures.setdefault(cause, f"{text} ({_box_answer(response)}). The next sync tries again.")

    def _tell_what_a_full_sync_lost(self, walk: BoxWalk, checkpoint: WalkCheckpoint) -> None:
        """A full sync that Box did not let read everything ends partial: a folder or an account's files it could not list
        to the end, or the position its later changes are read from. What it read is kept, nothing unread is unlinked
        (``full_sync_coverage``), and the next run reads what is left. A folder Box settled (closed to its owner, say) and
        an account it refuses are neither: those are told on their own. Told after a 429 too: Box's limits, which have a
        notice of their own, do not say what is missing."""
        lost: dict[str, tuple[str, object]] = {}
        if checkpoint.anchor is None:
            lost["events"] = ("Box's event stream could not be read, so the changes made in Box after this full sync are "
                              "applied only once a later sync has read all of Box again", self._anchor_refusal)
        # A refusal of the app is told as such (``_app_is_refused``).
        if not self._read_complete and not self._app_refused:
            folders = walk.report.roots_failed
            accounts = [u.source_user_id for u in walk.in_scope
                        if u.source_user_id not in walk.roots_listed and walk.can_act_as(u.source_user_id)]
            where = " and ".join(part for part in (
                f"in the Box folder {_ids(folders)}" if folders else "",
                f"of the Box user {_ids(accounts)}" if accounts else "",
            ) if part)
            lost["files"] = (f"This full sync could not read all files and folders{f' {where}' if where else ''}, so some may "
                             "be missing from search or out of date", self._unread_answer)
        for cause, (text, answer) in lost.items():
            self._run_failures.setdefault(cause, f"{text} ({_box_answer(answer)}). The next sync tries again.")

    def _changes_not_kept(self) -> None:
        """PipesHub's own store could not give, or keep, the Box changes still to apply (their marks, or how far the event
        stream was read): the run ends partial and says so."""
        self._read_complete = False
        self._run_failures.setdefault("changes", (
            "PipesHub could not read or save its own list of the Box changes still to apply, so some changes made in Box "
            "may not be applied yet. The next sync tries again. If this keeps happening, check PipesHub's databases, then "
            "run a Full sync."))

    def _parse_box_timestamp(self, ts_str: Optional[str], field_name: str, entry_name: str) -> int:
        """Helper to parse Box timestamps safely."""
        if ts_str:
            try:
                # Handle Box's ISO format
                return int(datetime.fromisoformat(ts_str.replace('Z', '+00:00')).timestamp() * 1000)
            except Exception as e:
                self.logger.debug(f"Could not parse {field_name} for {entry_name}: {e}")

        # Fallback to current time
        return int(datetime.now(timezone.utc).timestamp() * 1000)

    def _to_dict(self, obj: Optional[object]) -> Dict[str, Optional[object]]:
        """
        Safely converts Box SDK objects or mixed responses to dictionary.
        Returns Dict[str, Optional[object]] to satisfy strict linter (ANN401).
        """
        if obj is None:
            return {}

        if isinstance(obj, dict):
            return obj

        if hasattr(obj, 'to_dict') and callable(getattr(obj, 'to_dict')):
            return obj.to_dict()

        if hasattr(obj, 'response_object'):
            val = getattr(obj, 'response_object')
            if isinstance(val, dict):
                return val

        return {}

    async def _process_box_entry(
        self,
        entry: Dict,
        user_id: str,
        user_email: str,
        record_group_id: str,
        *,
        ds: BoxDataSource,
        listing: Listing | None = None,
        place: Ancestry | None = None,
        scope: BoxScope | None = None,
        apply_indexing_switches: bool = True,
    ) -> Optional[RecordUpdate]:
        """
        Process a single Box entry and detect changes. ``ds`` is the identity its collaborators are read as, unless
        ``listing`` (from a walk) already holds that read, with the folder the entry was listed in and who sees it at
        their root.

        Nothing the folder and owner filters leave out is written: ``place`` (or ``listing.place``) is where the entry
        sits among the folders; without one, an entry its owner read is placed by its path, and any other cannot be
        placed, so it is not written. ``scope`` (a reindex's, read just before) replaces this run's.
        ``apply_indexing_switches`` False (a reindex) stores no record AUTO_INDEX_OFF for the indexing switches.
        """
        try:
            entry_type = entry.get('type')
            entry_id = entry.get('id')
            entry_name = entry.get('name')

            if not entry_id or not entry_name:
                self.logger.warning(
                    "Skipping a Box entry without an id or a name", extra={"item_id": entry_id, "item_type": entry_type}
                )
                return None

            # Box hides an inactive owner's content from collaborators; a listing that still shows it is not followed,
            # or it would write back the grants taken off that content.
            if str((entry.get('owned_by') or {}).get('id') or '') in self._hidden_owners:
                return None

            if not await self._in_scope(entry, user_id, listing.place if listing is not None and listing.place else place,
                                        scope=scope):
                return None

            # Apply the file type and date filters to files
            if entry_type == 'file' and not self._should_include_file(entry):
                self.logger.debug(f"File {entry_name} filtered out by the file type or date filter")
                # One synced before goes (``_remove_filtered_files``), as the folder and owner filters remove theirs:
                # only for what it holds (a missing date is no verdict), and never on a reindex, which reads no more.
                if scope is None and apply_indexing_switches and not self._should_include_file(
                    entry, missing_date_excludes=False
                ):
                    self._filtered_files.add(entry_id)
                return None
            self._filtered_files.discard(entry_id)

            path_collection = entry.get('path_collection', {}).get('entries', [])
            path_parts = [p.get('name') for p in path_collection if p.get('name')]
            path_parts.append(entry_name)
            file_path = '/' + '/'.join(path_parts)

            parent_external_record_id = None
            if path_collection:
                parent_folder = path_collection[-1]
                parent_id = parent_folder.get('id')
                if parent_id and parent_id != '0':
                    parent_external_record_id = parent_id

            existing_record = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, entry_id
            )
            if listing is not None:
                # Where it was listed, whatever its path says to whoever listed it: a collaborator's path stops at the
                # shared folder.
                if listing.parent is KEEP_PARENT:
                    parent_external_record_id = existing_record.parent_external_record_id if existing_record else None
                else:
                    parent_external_record_id = listing.parent

            is_file = entry_type == 'file'
            record_type = RecordType.FILE

            source_created_at = self._parse_box_timestamp(entry.get('created_at'), 'created_at', entry_name)
            source_updated_at = self._parse_box_timestamp(entry.get('modified_at'), 'modified_at', entry_name)
            current_timestamp = int(datetime.now(timezone.utc).timestamp() * 1000)

            mime_type_enum = get_mimetype_enum_for_box(entry_type, entry_name)
            mime_type = mime_type_enum.value

            record_id = existing_record.id if existing_record else str(uuid.uuid4())
            version = (existing_record.version + 1) if existing_record else 1

            file_size = 0
            if is_file:
                raw_size = entry.get('size')
                if raw_size is not None:
                    file_size = int(raw_size)
                else:
                    self.logger.warning(f"Size field missing for file {entry_name}")

            web_url = f"https://app.box.com/{entry_type}/{entry_id}"

            # Shared by me: item has a shared link or was explicitly shared
            is_shared = bool(entry.get('shared_link'))
            # Shared with me: item is owned by someone else (e.g. from collaboration list)
            owned_by = entry.get('owned_by') or {}
            owner_id = str(owned_by.get('id', '')) if owned_by else ''
            is_shared_with_me = bool(owner_id and owner_id != user_id)

            file_record = FileRecord(
                id=record_id,
                org_id=self.data_entities_processor.org_id,
                record_name=entry_name,
                record_type=record_type,
                record_group_type=RecordGroupType.DRIVE,
                external_record_id=entry_id,
                external_record_group_id=record_group_id,
                parent_external_record_id=parent_external_record_id,
                parent_record_type=RecordType.FILE if parent_external_record_id else None,
                version=version,
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                mime_type=mime_type,
                weburl=web_url,
                created_at=current_timestamp,
                updated_at=current_timestamp,
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
                is_file=is_file,
                preview_renderable=is_file,
                size_in_bytes=file_size,
                extension=get_file_extension(entry_name) if is_file else None,
                path=file_path,
                etag=entry.get('etag'),
                sha1_hash=entry.get('sha1'),
                external_revision_id=content_revision(entry),
                is_shared=is_shared,
                authored_by=box_person(entry.get('created_by')),
                last_modified_by=box_person(entry.get('modified_by')),
                owners=[owner] if (owner := box_person(owned_by)) else [],
            )

            # Collaborations created on an ancestor are not copied here: the child inherits them. A read that did not
            # list every collaboration (refused, cut short, or not made) says nothing about who may read the item, so
            # its grants are only added to the stored ones, never put in their place, not even by a full sync's first
            # write. The shared link's grant is applied either way.
            acl = listing.acl if listing is not None else await self._read_entry_acl(entry, ds=ds)
            links = link_grants(entry, self.data_entities_processor.org_id)
            permissions: list[Permission] | None = None
            acl_complete = acl is not None and acl.complete
            if acl_complete and not acl.gated:
                # Who it grants now, and when those grants end (``expiry.py``).
                await self._expiries.note(str(entry_id), acl)
            if acl_complete:
                final_permissions_map = {p.external_id: p for p in acl.permissions}
                final_permissions_map.update({p.external_id: p for p in links})
                permissions = list(final_permissions_map.values())
                file_record.rewrite_permissions = True
                # The listed collaborations are the ones created on this item, so they are its direct shares. Left
                # None when the read was not whole, or not made without a licence key, which keeps the stored
                # SHARED_WITH people.
                file_record.shared_with = None if acl.gated else [
                    person for p in acl.permissions
                    if p.entity_type == EntityType.USER and p.type != PermissionType.OWNER
                    and (person := box_person({"id": p.external_id, "login": p.email}))
                ]
            else:
                file_record.adds_permissions = True
                permissions = links or None

            # Manual indexing is Box's one indexing switch. There is none for shared items: each item is stored once,
            # as its owner's, and everyone who can see it gets access to that one record, so "shared by me" or "shared
            # with me" would depend on who looks. FILES answers "off" only while manual indexing is on, as for Drive
            # and Dropbox, so every record then waits for "Manual index".
            if (
                self.indexing_filters and apply_indexing_switches
                and not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
            ):
                file_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            # Link shared-with-me records to the user's "Shared with Me" record group (for future collaboration sync)
            # A walk names who sees the item at their root (only top-level items are seen so), and where it was listed.
            keeps_place = listing is None
            if is_shared_with_me and user_email:
                if owner_id in self._synced_box_user_ids:
                    # The owner's drive stays the file's home, and so does its place in their folders:
                    # regrouping it under this user cut the owner off and made opening it 404.
                    file_record.external_record_group_id = owner_id
                    if existing_record:
                        if keeps_place:
                            file_record.parent_external_record_id = existing_record.parent_external_record_id
                            file_record.parent_record_type = existing_record.parent_record_type
                        file_record.path = await self._stored_path(existing_record)
                elif existing_record and not self._user_list_complete:
                    # The owner may be on a page of users that couldn't be read: keep the stored home.
                    file_record.external_record_group_id = existing_record.external_record_group_id
                    if keeps_place:
                        file_record.parent_external_record_id = existing_record.parent_external_record_id
                        file_record.parent_record_type = existing_record.parent_record_type
                    file_record.path = await self._stored_path(existing_record)
                elif not self._user_list_complete and owner_id and await self.data_entities_processor.get_user_by_source_id(
                    owner_id, self.connector_id
                ):
                    # A new item whose owner we already know from an earlier sync still belongs in their drive.
                    file_record.external_record_group_id = owner_id
                elif existing_record and owner_id and existing_record.external_record_group_id == owner_id and (
                    listing is None or listing.seer_logins is None
                ):
                    # A move put it there with what is stored in it, which names that drive too: naming none, it would lend that nothing.
                    file_record.external_record_group_id, file_record.record_group_type = owner_id, None
                else:
                    file_record.external_record_group_id = None
                    if existing_record and existing_record.external_record_group_id not in (None, owner_id) and (
                        listing is not None and listing.seer_logins is not None
                    ):
                        # A walk writes it next. It moved, and naming no drive it would stay in the one it left.
                        await self._cut_from_their_place([existing_record], drive=NO_DRIVE)
                file_record.shared_with_me_record_group_ids = [f"0S:{user_email.lower()}"]
            if listing is not None and listing.seer_logins is not None:
                file_record.shared_with_me_record_group_ids = [f"0S:{login.lower()}" for login in listing.seer_logins]
            file_record.parent_record_type = RecordType.FILE if file_record.parent_external_record_id else None

            # Every read carries what the metadata reader asks for; a change in Box may move no timestamp, so it is
            # applied each time.
            metadata_moved = is_file and apply_source_metadata(
                file_record, existing_record, source_metadata().box_metadata(entry, held_metadata(existing_record))
            )
            file_record.source_attributes = self._attributes.values(entry)

            if listing is not None and (
                existing_record is None or existing_record.parent_external_record_id != file_record.parent_external_record_id
            ):
                self._arrived_at_write.add(str(entry_id))

            # Determine if new or updated
            if existing_record:
                is_content_modified = existing_record.external_revision_id != file_record.external_revision_id
                # Always return update if exists to ensure permissions sync
                return RecordUpdate(
                    record=file_record,
                    is_new=False,
                    is_updated=True,
                    is_deleted=False,
                    metadata_changed=is_content_modified or metadata_moved,
                    content_changed=is_content_modified,
                    permissions_changed=permissions is not None,
                    new_permissions=permissions or [],
                    external_record_id=entry_id,
                    permissions_known=acl_complete,
                )
            else:
                return RecordUpdate(
                    record=file_record,
                    is_new=True,
                    is_updated=False,
                    is_deleted=False,
                    metadata_changed=False,
                    content_changed=False,
                    permissions_changed=False,
                    new_permissions=permissions or [],
                    external_record_id=entry_id,
                    permissions_known=acl_complete,
                )

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error processing Box entry {entry.get('id')}: {e}")
            self._mark_read_incomplete(e)
            return None

    async def _in_scope(
        self, entry: dict, reader_id: str, place: Ancestry | None, *, scope: BoxScope | None = None,
        owner_view: bool = False,
    ) -> bool:
        """Whether the filters keep an entry read by ``reader_id``. Without ``place``, an owner's own read places the
        entry by its path, which holds every folder above it; another reader's path stops at what is shared with it,
        so in a run the entry is placed where this run found it, if it did. ``owner_view`` (the event path, where an
        event that names no owner is read as its actor): one the folders cannot place yet is placed by one read as
        its owner. Only this run's scope notes what it sees (``_saw``, ``_left_scope``).

        A stored record the filters do not remove (they cannot place it, or one of their In values is not found:
        ``Check.removable`` False) is kept up to date: written again from this read, so a share removed in Box is
        removed here too. Nothing new outside the filters is written."""
        checked = scope or self._scope
        if checked.is_everything:
            return True
        if place is None and str((entry.get('owned_by') or {}).get('id') or '') == str(reader_id or ''):
            place = owner_view_place(entry)
        owner = str((entry.get('owned_by') or {}).get('id') or '')
        if place is None and scope is None:
            place = self._seen.get(str(entry.get('id') or ''), (None, None))[0]
            if (
                place is None and not checked.folders.is_everything and not self._can_read_as(owner)
                and await self.filters_theirs(owner) is False
            ):
                place = owner_view_place(entry)
        check = checked.check(entry.get('owned_by'), place)
        if owner_view and scope is None and place is None and check.outcome is ScopeOutcome.UNKNOWN:
            place = await self._owner_view(entry) or await self._place_in_its_folder(entry)
            if place is not None:
                check = checked.check(entry.get('owned_by'), place)
        if (
            scope is not None and place is not None and place.complete and entry.get('type') == 'file'
            and not checked.folders.exclude and not checked.folders.is_everything
            and checked.folders.outcome(place) is ScopeOutcome.SKIP
        ):
            # A reindex: a file whose owner's path names no chosen folder is out of the folder filter's In wherever
            # the chosen folders are found, so it is not written. Its removal waits for a sync.
            return False
        kept = check.outcome.in_scope or (not check.removable and await self._stored(str(entry.get('id') or '')))
        if scope is not None:
            return kept
        if kept:
            self._saw(entry, place)
            if check.outcome is ScopeOutcome.PASS_THROUGH and place is not None:
                await self._note_moved_above_chosen(entry, place)
        else:
            if owner_view and check.outcome is ScopeOutcome.UNKNOWN and owner in self._refused_ids:
                # Its owner can say later whether the folder filter keeps it: the change waits for them.
                self._read_complete = False
            await self._left_scope(entry, check, place)
        return kept

    async def _note_moved_above_chosen(self, entry: dict, place: Ancestry) -> None:
        """A folder the folder filter's In keeps only because it holds a chosen folder, met where it is not stored: what
        it holds may have been in scope only through the folder it left, so it goes to the removal helper, which places
        what is stored under it below it and removes what is out of scope now (``remove_records_found_outside``)."""
        item_id = str(entry.get('id') or '')
        if not item_id or item_id in self._candidates:
            return
        try:
            stored = await self.data_entities_processor.get_record_by_external_id(self.connector_id, item_id)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.scope.lookup_failed", e, include_error_text=False)
            self._read_complete = False
            return
        if stored is not None and (stored.parent_external_record_id or None) != (place.parents[0] if place.parents else None):
            self._candidates.add(item_id)

    async def _listed_in_scope(self, entry: dict) -> bool:
        """For a listing outside a walk (the event path's regroup): False for an item the filters leave out by its own ID or by its
        owner, which is then not listed into, read further or written; a stored record of it goes to the removal."""
        if self._scope.is_everything:
            return True
        check = self._scope.check_unplaced(entry)
        if check.outcome is ScopeOutcome.SKIP and not check.walk_through:
            await self._left_scope(entry, check)
            return False
        return True

    async def _stored(self, item_id: str) -> bool:
        try:
            return bool(item_id) and await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, item_id,
            ) is not None
        except Exception as e:
            # Unknown whether it is stored: not written, and this run's read is not complete.
            error_class.log_skipped_failure(self.logger, "box.scope.lookup_failed", e, include_error_text=False)
            self._read_complete = False
            return False

    def _saw(self, entry: dict, place: Ancestry | None) -> None:
        if entry.get('id'):
            self._seen[str(entry['id'])] = (place, entry.get('owned_by'))
            self._note_owners([entry.get('owned_by')])

    def _note_owners(self, owned_by: Iterable[dict | None]) -> None:
        """Learn the login of each Box ID the owner filter names from the owners this run met (a user list entry or an
        item's ``owned_by``): only by a login is a stored record with no drive matched to its owner."""
        if self._scope.owners.is_everything:
            return
        for user in owned_by:
            box_id = str((user or {}).get('id') or '')
            if box_id and (user or {}).get('login') and f"id:{box_id}" in self._scope.owners.folder_ids:
                self._owner_logins[box_id] = str(user['login']).lower()

    async def _left_scope(self, entry: dict, check: Check, place: Ancestry | None = None) -> None:
        """An item the filters leave out: it is not written. A stored record of it is noted for the removal helper,
        which alone removes stored records (``_remove_out_of_scope``); a record the helper may not remove yet (an In
        value not found) is only left alone."""
        item_id = str(entry.get('id') or '')
        if not item_id:
            return
        self._seen[item_id] = (place, entry.get('owned_by'))
        self._note_owners([entry.get('owned_by')])
        above = place.parents if place is not None else ()
        for folder_id in (item_id if entry.get('type') == 'folder' else '', *above):
            if folder_id in self._scope.folders.folder_ids:
                await self._remember_folder_owner(folder_id, entry.get('owned_by'))
        if check.removable and item_id not in self._candidates and await self._stored(item_id):
            self._candidates.add(item_id)

    async def folder_filter_owners(self, *, fresh: bool = False) -> dict[str, str]:
        """The owners walks met of the folder filter's folders. A failed read raises: it is not "no owner known"."""
        if fresh or self._folder_owners is None:
            saved = await self.box_cursor_sync_point.read_sync_point(self.FOLDER_OWNERS_KEY)
            owners = (saved or {}).get("owners") or {}
            if isinstance(owners, str):
                owners = json.loads(owners or "{}")
            self._folder_owners = {str(k): str(v) for k, v in owners.items() if k and v} if isinstance(owners, dict) else {}
        return self._folder_owners

    async def filters_theirs(self, owner: str) -> bool | None:
        """Whether one of the folder filter's folders is this owner's. If none is, nothing of theirs lies in one, as
        whoever owns a folder owns all that is in it. None when it is not known of each whose it is now: no walk met it
        and nobody chose it in the folder browser, In did not find it, or its owner is not in the company."""
        met, folders = await self.folder_filter_owners(), self._scope.folders
        whose = [
            None if f in folders.missing
            else self._chosen_owner_hints.get(f) or met.get(f) or await self._browsed_owner(f)
            for f in folders.folder_ids
        ]
        if owner in whose:
            return True
        return None if not owner or any(o not in self._box_logins for o in whose) else False

    async def _remember_folder_owner(self, folder_id: str, owned_by: dict | None) -> None:
        """Keep the owner of a folder the folder filter names, met by the walk; only the filter's folders are kept."""
        owner = str((owned_by or {}).get('id') or '')
        if not owner:
            return
        try:
            known = await self.folder_filter_owners()
            if known.get(folder_id) == owner:
                return
            chosen = self._scope.folders.folder_ids
            kept = {k: v for k, v in known.items() if k in chosen}
            kept[folder_id] = owner
            # As JSON text: a sync point is stored as flat properties, and Neo4j refuses a map as a property value.
            await self.box_cursor_sync_point.update_sync_point(
                self.FOLDER_OWNERS_KEY, {"keepOnFullSync": True, "owners": json.dumps(kept, sort_keys=True)},
            )
            # Only once saved: a write that failed is made again when the walk meets the folder next.
            self._folder_owners = kept
        except Exception as e:
            # Without it a picker shows no owner and ``filters_theirs`` does not know: the sync goes on, and the next walk
            # that meets the folder retries.
            error_class.log_failure(self.logger, "box.folder_owners.save_failed", e, include_error_text=False)

    async def _stored_path(self, existing_record: Record) -> str | None:
        """The stored path of an item, which lives on its file record, not the base Record a lookup returns."""
        # A read that fails raises rather than answering None, which would erase the item's place in its owner's tree.
        stored = await self.data_entities_processor.get_file_record_by_id(existing_record.id)
        return stored.path if stored is not None else None

    async def _read_entry_acl(self, entry: dict, *, ds: BoxDataSource) -> AclRead:
        """The collaborator read of an entry written outside a walk, as ``ds``. Box answering ``has_collaborations``
        false is a complete, empty list; only that skips the read (it is true for inherited collaborations too)."""
        if has_no_collaborations(entry):
            return AclRead.none_listed()
        if await self._copies_no_source_access():
            # Unlicensed: no collaborator is read, and the processor keeps the stored grants (``BoxPermissionsMixin``).
            return AclRead.not_read_without_licence()
        read = await read_item_acl(ds, str(entry.get('id')), str(entry.get('type')))
        if not read.complete:
            self.logger.warning(
                "box.acl.unread", extra={"item_id": str(entry.get('id')), "acl_status": read.status.value}
            )
            if not self._is_final_answer(read.failure):
                self._mark_read_incomplete(read.failure)
        return read

    async def _process_box_items_generator(
        self,
        entries: List[Dict],
        user_id: str,
        user_email: str,
        record_group_id: str,
        *,
        ds: BoxDataSource,
    ) -> AsyncGenerator[Tuple[Optional[FileRecord], List[Permission], RecordUpdate], None]:
        """
        Process Box items and yield FileRecord, permissions, and RecordUpdate.
        """
        for entry in entries:
            record_update = await self._process_box_entry(
                entry=entry,
                user_id=user_id,
                user_email=user_email,
                record_group_id=record_group_id,
                ds=ds,
            )

            if record_update:
                if record_update.is_deleted:
                    yield None, [], record_update
                elif record_update.is_updated:
                    yield record_update.record, record_update.new_permissions or [], record_update
                elif record_update.is_new:
                    yield record_update.record, record_update.new_permissions or [], record_update

    async def _handle_record_updates(self, record_update: RecordUpdate) -> None:
        """Handle record updates (modified or deleted records)."""
        try:
            if record_update.is_deleted:
                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, record_update.external_record_id
                )
                if existing_record:
                    await self.data_entities_processor.on_record_deleted(
                        record_id=existing_record.id
                        )

            elif record_update.is_updated:
                # Update the record
                await self.data_entities_processor.on_new_records([
                    (record_update.record, record_update.new_permissions or [])
                ])

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error handling record update: {e}")
            self._mark_read_incomplete(e)

    async def _sync_users(self, *, full_sync: bool = False) -> List[AppUser]:
        """The Box accounts to link: the enterprise's managed users that can sign in.

        After a complete list, a stored account Box lists as unable to sign in is withdrawn with its grants at once.
        One Box no longer lists is withdrawn the same way, unless many are missing together: those wait until several
        complete lists agree, and a full sync that holds them does not walk them, so its read is incomplete. A list read
        only in part changes nobody: it keeps only the accounts already linked and withdraws none, so a page that failed
        cannot take anyone's access away.
        """
        self._user_list_complete = False
        self._newly_linked_ids = frozenset()
        self._refused_ids = frozenset()
        self._accounts_held = False
        self._linked_before = {}
        self._hidden_this_run = {}
        self._linked_users = {}
        self._listed_users = []
        try:
            self.logger.info("Syncing Box users...")
            entries, listed_all = await self._list_box_users()
            can_sign_in: dict[str, dict] = {}
            cannot_sign_in: dict[str, dict] = {}
            without_status = 0
            for entry in entries:
                box_id = str(entry.get('id') or '')
                if not box_id:
                    continue
                if not entry.get('status'):
                    without_status += 1
                    continue
                (can_sign_in if entry['status'] in SIGN_IN_STATUSES else cannot_sign_in)[box_id] = entry
            if without_status:
                # Every Box user has a status; an answer without one says nothing about who may sign in.
                self.logger.warning(
                    "Box listed users without a status; the user list is taken as not read in full",
                    extra={"users_without_status": without_status},
                )
                listed_all = False
            # Facts of the entries read, so they hold on a partial list too: Box answers As-User for these with a 401,
            # and shows none of a hidden owner's content to its collaborators (keep-available resets on reactivation).
            self._cannot_sign_in_ids = frozenset(cannot_sign_in)
            self._hidden_owners = {
                box_id: str(e.get('login') or '') for box_id, e in cannot_sign_in.items()
                if e.get('is_collaborated_content_available_when_owner_inactive') is not True
            }

            self._box_logins = {
                str(e.get('id')): str(e.get('login') or '').lower() for e in entries if e.get('id') and e.get('login')
            }
            linked = await self.data_entities_processor.get_app_user_links(self.connector_id)
            linked_ids = {str(link.source_user_id) for link in linked if link.source_user_id}
            if not listed_all:
                # Even a 403 counts: users not listed here are never walked, and incremental runs can't catch up.
                self._read_complete = False
                if not self._sign_in_refused:
                    self._run_failures.setdefault("users", (
                        "Box's user list could not be read to the end, so no account was linked or removed and no "
                        "change applied. The next sync tries again."))
                kept = [self._app_user(e) for box_id, e in can_sign_in.items() if box_id in linked_ids and e.get('login')]
                self.logger.warning(
                    "Box user list read only in part: no account is linked or withdrawn this run",
                    extra={"accounts_kept": len(kept)},
                )
                self._linked_users = {u.source_user_id: u for u in kept}
                return kept

            await self._withdraw_departed_accounts(linked, set(can_sign_in), set(cannot_sign_in), full_sync=full_sync)
            self._user_list_complete = True
            self._listed_users = list(can_sign_in.values()) + list(cannot_sign_in.values())
            self._synced_box_user_ids = frozenset(can_sign_in)
            self._newly_linked_ids = frozenset(can_sign_in) - linked_ids
            for link in linked:
                if link.source_user_id and str(link.source_user_id) in can_sign_in and link.id:
                    self._linked_before.setdefault(str(link.source_user_id), set()).add(link.id)
            app_users = [self._app_user(e) for e in can_sign_in.values() if e.get('login')]
            self._linked_users = {u.source_user_id: u for u in app_users}
            self.logger.info(
                "Synced Box users", extra={"users_linked": len(app_users), "users_cannot_sign_in": len(cannot_sign_in)}
            )
            return app_users

        except Exception as e:
            # Nobody is linked or withdrawn on a run that could not tell who is linked now.
            error_class.log_skipped_failure(self.logger, "box.users.sync_failed", e, include_error_text=False)
            self._read_complete = False
            self._user_list_complete = False
            self._run_failures.setdefault("users", (
                f"The Box user list could not be read or stored ({type(e).__name__}), so no account was linked or "
                "removed and no change applied. The next sync tries again."))
            return []

    async def _withdraw_departed_accounts(
        self, linked: list, can_sign_in: set[str], cannot_sign_in: set[str], *, full_sync: bool = False,
    ) -> None:
        """Withdraw, with their grants, the stored accounts a complete list shows unable to sign in (that is evidence)
        and those it no longer shows. Many missing together may be a list Box cut short rather than people who left,
        so those wait until the same accounts are missing from several complete lists in a row; the owner is told once
        per hold, however often the missing set changes while it lasts."""
        unable = [link for link in linked if link.source_user_id and str(link.source_user_id) in cannot_sign_in]
        absent = [
            link for link in linked
            if link.source_user_id and str(link.source_user_id) not in can_sign_in | cannot_sign_in
        ]
        due = False
        try:
            # Called on every complete list, absent accounts or not, so a read with few missing ends a hold.
            due, _ = await absent_accounts_due(
                self.user_sync_point, {str(link.source_user_id) for link in absent}, len(linked),
                get_epoch_timestamp_in_ms(),
            )
        except Exception as e:
            # Nobody missing loses access on a run that could not tell whether the hold is over.
            error_class.log_failure(self.logger, "box.accounts.withdrawal_hold_failed", e, include_error_text=False)
        holding = bool(absent) and not due
        if holding:
            self._accounts_held = True
            if full_sync:
                # A full sync walks only the accounts listed, so it did not read the held ones' content, which may still
                # be in Box: the platform must not unlink it. An incremental run removes nothing it did not see, and
                # holding its events would hold every revocation for as long as the hold lasts.
                self._read_complete = False
        # Told once per hold, however often the missing set changes and whatever a full sync's prep deletes: the hold's
        # count lives in a sync point, which the prep deletes, so whether the owner was told lives in KV.
        told = await self._hold_told()
        if holding and told is False:
            await self._note_hold_told(told=True)
            self.logger.warning(
                "Many linked Box accounts are missing from the user list; they keep their access until complete lists agree",
                extra={"accounts_missing": len(absent), "accounts_linked": len(linked)},
            )
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=f"{self.connector_instance_name or 'Box'} connector held back removing many users",
                message=(
                    f"{len(absent)} of {len(linked)} linked Box users are missing from the Box user list. They keep their "
                    f"access until {WITHDRAW_CONFIRMATIONS} syncs in a row agree: check that the Box app can still read "
                    "every user of the enterprise."
                ),
            )
        elif not holding and told is True:
            await self._note_hold_told(told=False)
        gone = unable + (absent if due else [])
        if not gone:
            return
        try:
            await self.data_entities_processor.withdraw_app_user_access(self.connector_id, gone, drop_grants=True)
            self.logger.info(
                "Withdrew the Box accounts that can no longer sign in or are gone", extra={"accounts_withdrawn": len(gone)}
            )
        except Exception as e:
            # They keep their access until a sync withdraws them; this run's read is not complete without it.
            error_class.log_failure(self.logger, "box.accounts.withdraw_failed", e, include_error_text=False, accounts=len(gone))
            self._read_complete = False

    async def _list_box_users(self) -> tuple[list[dict], bool]:
        """Every managed user of the enterprise, paged by marker (Box refuses an offset above 10,000), and whether the
        list was read to the end."""
        entries: list[dict] = []
        marker: str | None = None
        seen_markers: set[str] = set()
        while True:
            response = await self.data_source.users_get_users(
                limit=USERS_PAGE, usemarker=True, marker=marker, user_type='managed', fields=USER_FIELDS,
            )
            if not response.success:
                self.logger.warning(f"Failed to fetch users: {response.error}")
                if response.status == 403:
                    self._refused_scope(
                        "users", response, "Manage users",
                        "to list its users, so no account was linked or removed and no change applied",
                        fails=True,
                    )
                elif not self._is_sign_in_refusal(response):
                    self._failed_read("users", response, "Box's user list could not be read in full, so no account "
                                      "was linked or removed and no change applied")
                if response.status == 403:
                    self.logger.error(
                        "Box refused to list users (403), so no one's files can be synced. In the Box "
                        "Developer Console, turn on the app's 'Manage users' scope, then have a Box admin "
                        "re-authorize the app in the Box Admin Console."
                    )
                if self._is_sign_in_refusal(response):
                    self._sign_in_refused = True
                return entries, False
            data = self._to_dict(response.data)
            entries.extend(data.get('entries') or [])
            marker = data.get('next_marker') or None
            if marker is None:
                return entries, True
            if marker in seen_markers:
                self.logger.warning("Box gave the same user-list marker twice; the list is taken as not read to the end")
                return entries, False
            seen_markers.add(marker)

    def _app_user(self, entry: dict) -> AppUser:
        return AppUser(
            app_name=self.connector_name,
            connector_id=self.connector_id,
            source_user_id=str(entry.get('id')),
            org_id=self.data_entities_processor.org_id,
            email=entry.get('login', ''),
            full_name=entry.get('name', ''),
            is_active=entry.get('status') in SIGN_IN_STATUSES,
            title=entry.get('job_title')
        )

    async def _get_app_users_by_emails(self, emails: List[str]) -> List[AppUser]:
        """
        Get AppUser objects by their email addresses.
        Uses singular fetches since batch fetch is unavailable on tx_store.
        """
        if not emails:
            return []

        found_users = []
        try:
            for email in emails:
                user = await self.data_entities_processor.get_app_user_by_email(
                    email=email,
                    connector_id=self.connector_id
                )
                if user:
                    found_users.append(user)

            if len(found_users) < len(emails):
                missing_count = len(emails) - len(found_users)
                self.logger.debug(f"⚠️ {missing_count} user(s) not found in database for provided emails")

            return found_users

        except Exception as e:
            # Without its text: a store's error can quote the address it was asked for.
            error_class.log_skipped_failure(
                self.logger, "box.app_users.lookup_failed", e, include_error_text=False, accounts=len(emails)
            )
            self._mark_read_incomplete(e)
            return []

    async def _sync_record_groups(
        self, users: List[AppUser], *, walked: set[str] | None = None,
    ) -> dict[str, list[RecordGroup]]:
        """
        Sync Box drives as RecordGroup entities.
        In Box, each user has a root "All Files" folder (folder_id='0') which acts as their drive.
        RecordGroup represents this drive, while individual folders and files are FileRecords.
        Each account walked (every one, unless ``walked`` names them) gets its own grant on its drive. Any other keeps
        the grant it holds: one read again gets it once that read completes (``_reread_returning_accounts``). Returns
        those others' groups.
        """
        unwalked: dict[str, list[RecordGroup]] = {}
        try:
            self.logger.info("Syncing Box record groups (user drives)...")
            # The app's own drive is read without As-User, since Box refuses its own id; that needs the id first.
            await self.data_source.service_account_id()

            for user in users:
                if self._sign_in_refused:
                    break
                groups = await self._drive_groups(user)
                if groups is None:
                    continue
                if walked is None or user.source_user_id in walked:
                    await self.data_entities_processor.on_new_record_groups([(g, self._drive_owner(user)) for g in groups])
                else:
                    # None keeps the stored grants.
                    await self.data_entities_processor.on_new_record_groups([(g, None) for g in groups])
                    unwalked[user.source_user_id] = groups

            self.logger.info("Box record groups sync completed")

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error syncing Box record groups: {e}")
            self._mark_read_incomplete(e)
        return unwalked

    @staticmethod
    def _drive_owner(user: AppUser) -> list[Permission]:
        """The account's own grant on its drive and on its "Shared with Me" group."""
        return [Permission(
            external_id=user.source_user_id,
            email=user.email,
            type=PermissionType.OWNER,
            entity_type=EntityType.USER
        )]

    async def _drive_groups(self, user: AppUser) -> list[RecordGroup] | None:
        """The account's drive (its root "All Files", read as it) and its "Shared with Me" group, or None when the root
        could not be read: not at all for an account this run does not act as."""
        if not self._may_act_as(user.source_user_id):
            return None
        try:
            # Folder '0' is the user's root "All Files": it is read as that user.
            ds = self.data_source.for_user(user.source_user_id)
        except ValueError as e:
            self.logger.warning(f"Could not act as a Box account: {e}", extra={"source_user_id": user.source_user_id})
            self._mark_read_incomplete(e)
            return None

        response = await ds.folders_get_folder_by_id(folder_id='0')

        if not response.success:
            if self._refused_as_user(response):
                await self._settle_refused_as_user(user, response)
                return None
            self.logger.warning(
                f"Could not fetch a Box account's root folder: {response.error}",
                extra={"source_user_id": user.source_user_id},
            )
            self._mark_read_incomplete(response)
            return None

        root_folder = self._to_dict(response.data)

        # Create RecordGroup for user's drive (their "All Files" root storage)
        record_group = RecordGroup(
            name=f"{user.full_name or user.email}'s Box",
            org_id=self.data_entities_processor.org_id,
            external_group_id=user.source_user_id,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            group_type=RecordGroupType.DRIVE,
            web_url=root_folder.get('shared_link', {}).get('url') if root_folder.get('shared_link') else None,
            source_created_at=int(datetime.fromisoformat(root_folder.get('created_at', '').replace('Z', '+00:00')).timestamp() * 1000) if root_folder.get('created_at') else None,
            source_updated_at=int(datetime.fromisoformat(root_folder.get('modified_at', '').replace('Z', '+00:00')).timestamp() * 1000) if root_folder.get('modified_at') else None,
        )

        # Shared with Me: virtual group for items shared with this user (e.g. via collaborations)
        shared_with_me_record_group = RecordGroup(
            name=f"{user.full_name or user.email}'s Shared with Me",
            org_id=self.data_entities_processor.org_id,
            # Lowercase, as every record that links to it builds the key: the stores compare it as exact text.
            external_group_id=f"0S:{user.email.lower()}",
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            group_type=RecordGroupType.DRIVE,
            is_internal=True,
        )
        return [record_group, shared_with_me_record_group]

    async def _settle_refused_as_user(self, user: AppUser, response: BoxResponse) -> None:
        """Box would not let the app act as this account (``_refused_as_user``): whose trouble it is. The account is not
        acted as again this run either way.

        - Its status, read as the service account, says it cannot sign in: Box's settled answer, final for this run, and
          the read stays complete. It is withdrawn now, as the next complete list would withdraw it.
        - Box still lets the app read as another account: only this one is refused (new terms to accept, a password to
          reset). It is set aside: the rest of Box is read, a full sync keeps what this account alone can read
          (``_keep_for_refused_accounts``), and the admin is told.
        - It lets the app read as nobody, or its code says so: the app is refused (``_app_is_refused``).
        - Nobody can tell (Box fails): this run's read is incomplete."""
        box_id = user.source_user_id
        if (response.code or "").lower() in _APP_REFUSALS:
            self._app_is_refused(response)
            return
        if box_id in self._known_refused:
            # Refused in an earlier run too, and a read of it is owed: asked as itself once a run, and nothing more.
            self._set_aside(box_id)
            return
        status, kept_available = None, None
        try:
            answer = await self.data_source.users_get_user_by_id(user.source_user_id, fields=ACCOUNT_STATUS_FIELDS)
            if answer.success:
                account = self._to_dict(answer.data)
                status = account.get('status')
                kept_available = account.get('is_collaborated_content_available_when_owner_inactive')
            else:
                # Box refusing the app itself here ends the run at its next step.
                self._mark_read_incomplete(answer)
        except Exception as e:
            error_class.log_skipped_failure(
                self.logger, "box.account_status.read_failed", e, include_error_text=False, source_user_id=user.source_user_id
            )
        if status and status not in SIGN_IN_STATUSES:
            self.logger.info(
                "Box refused As-User for an account that cannot sign in; it is withdrawn and not walked this run",
                extra={"source_user_id": user.source_user_id},
            )
            self._cannot_sign_in_ids = self._cannot_sign_in_ids | {user.source_user_id}
            await self._withdraw_unable_account(user, hidden=kept_available is not True)
            return
        another_reads = await self._another_account_reads(box_id)
        if another_reads is False:
            self._app_is_refused(response)
            return
        self.logger.warning("box.account.refused", extra={
            "source_user_id": box_id, "status": response.status, "code": response.code, "another_reads": another_reads,
        })
        self._set_aside(box_id)
        if another_reads is None:
            self._read_complete = False

    async def _note_failed_read_as(self, box_id: str, response: BoxResponse) -> None:
        """A read made as this account failed: the read is incomplete unless Box settled it. When Box refuses the
        account, whose trouble that is gets settled too."""
        user = self._linked_users.get(box_id)
        if user is not None and self._refused_as_user(response):
            await self._settle_refused_as_user(user, response)
        self._mark_read_incomplete(response)

    async def _another_account_reads(self, refused: str) -> bool | None:
        """Whether Box lets the app read as someone else, asked right after it refused this account; None when it cannot
        be told (the others failed for another reason)."""
        others = [box_id for box_id in self._linked_users if box_id != refused and self._may_act_as(box_id)]
        # Who read last in this run first, then others at random: were they always the first of Box's list, a few refused
        # accounts at its head would stand for the app.
        last = [box_id for box_id in others if box_id == self._answered_as]
        for box_id in [*last, *random.sample(others, min(OTHERS_ASKED, len(others)))]:
            answer = await self.data_source.for_user(box_id).folders_get_folder_by_id(ALL_FILES_ID, fields='id')
            if answer.success:
                self._answered_as = box_id
                return True
            if not self._refused_as_user(answer):
                return None
        return False

    def _set_aside(self, box_id: str) -> None:
        """Not acted as again this run, with the admin told in one line for all of them. A run finds only the accounts it has
        something to read as, so the line names none, or each run's would pass the filter of repeated notices as new; the
        log names them (``box.account.refused``)."""
        self._refused_ids = self._refused_ids | {box_id}
        self._run_notes["accounts_refused"] = (
            "Box does not let the app act as some of its active accounts, which the sync log names by their Box user ID. "
            "What only they can open was not read: it stays as it was last synced, and is read "
            "again once Box allows it. New terms to accept, a password to reset or an email address to confirm can be the "
            "cause.")

    def _app_is_refused(self, response: BoxResponse) -> None:
        """Box refuses the app's reads of content, whoever it acts as (a missing scope, a network it does not accept): this
        run reads no more of it, its changes stay owed, and it ends failed and says so."""
        self.logger.warning("box.app.content_refused", extra={"status": response.status, "code": response.code})
        self._app_refused, self._read_complete = True, False
        self._failed_read("content", response, _CONTENT_REFUSED)

    async def _withdraw_unable_account(self, user: AppUser, *, hidden: bool) -> None:
        """An account Box's status shows unable to sign in loses the connector and its grants now; when Box hides its
        content from its collaborators, they lose their grants on that content in this run too."""
        try:
            links = [
                link for link in await self.data_entities_processor.get_app_user_links(self.connector_id)
                if str(link.source_user_id) == user.source_user_id
            ]
            if links:
                await self.data_entities_processor.withdraw_app_user_access(self.connector_id, links, drop_grants=True)
        except Exception as e:
            # It keeps its access until a run withdraws it, so this run's read is not complete.
            error_class.log_failure(
                self.logger, "box.accounts.withdraw_failed", e, include_error_text=False, accounts=1,
            )
            self._read_complete = False
        if hidden:
            self._hidden_owners[user.source_user_id] = user.email
            self._hidden_this_run[user.source_user_id] = user.email
            await self._withhold_content_of({user.source_user_id: user.email})

    async def _withhold_content_hidden_this_run(self) -> None:
        """A walk or a re-read that met the 401 of an account it then found unable to sign in had already read some of that
        account's records, and wrote them, grants and all, after the hide step: once nothing more of the run is written,
        its content is withheld again."""
        if not self._hidden_this_run:
            return
        owners, self._hidden_this_run = dict(self._hidden_this_run), {}
        await self._withhold_content_of(owners)

    async def _run_sync_for_user(
        self, user: AppUser, readers: set[str] | None = None, *, budget: Callable[[], bool] | None = None,
    ) -> BoxWalk | None:
        """Walk one account's root as that account, as an account linked anew needs (its withdrawal took its grants):
        every top-level item there, stored or not, with its collaborators read as the account, and as the owner only
        where Box refuses the account. Children are placed where they are listed; a top-level item keeps its place.
        With ``readers``, the account's stored records the walk did not reach are then read again by the sweep's rule
        (``_sweep_returning``): while the account could not be acted as, no sweep could read them. ``budget`` replaces the
        run's bulk allowance (an owner walk's share of calls). The walk, or None when it failed."""
        try:
            self.logger.debug("Starting the walk of a Box account's files", extra={"source_user_id": user.source_user_id})
            walk = BoxWalk(
                self, [user], {**self._linked_users, user.source_user_id: user}, await self.data_source.service_account_id(),
                budget=budget or self._walk_budget,
            )
            await walk.run([user], as_seer=True)
            if walk.report.stopped:
                self._read_complete = False
            elif readers is not None and walk.report.finished and self._read_complete:
                await self._sweep_returning(user, walk, readers)
            self.logger.info("Finished the walk of a Box account's files", extra={"source_user_id": user.source_user_id})
            return walk
        except Exception as e:
            # Without its text: a store's or the SDK's error can quote what it was given, emails among it.
            error_class.log_skipped_failure(
                self.logger, "box.user_walk.failed", e, include_error_text=False, source_user_id=user.source_user_id
            )
            self._mark_read_incomplete(e)
            return None

    async def _sweep_returning(self, user: AppUser, walk: BoxWalk, readers: set[str]) -> None:
        """An account linked anew: what it owns that its root walk, finished and complete, did not reach is no longer
        among its files (``_settle_left_behind``)."""
        try:
            stored = await self.data_entities_processor.get_records_owned_by(
                self.connector_id, [user.email], [user.source_user_id],
            )
        except Exception as e:
            error_class.log_skipped_failure(
                self.logger, "box.owned_records.read_failed", e, include_error_text=False, source_user_id=user.source_user_id,
            )
            self._read_complete = False
            return
        sweep = _Sweep(walk.current_owner, unasked=set())
        await self._settle_left_behind(user, readers, await self._sweep_candidates(stored, set(walk.reached), sweep), sweep)

    async def _settle_left_behind(self, user: AppUser, readers: set[str], rows: list[dict], sweep: "_Sweep") -> None:
        """What is stored as an account's, linked anew, that its own read did not show: it moved on, or went, while the
        account could not be acted as. Asked about by the sweep's rule (``_sweep_unreached``), and written where it is now
        when someone still sees it; the rest is withheld (``_withhold_left_behind``). Nothing is deleted."""
        if not rows:
            return
        await self._reread_owned_records(
            user, readers, stored=rows, sweep=sweep, owner_reads=(user.email or "").lower() in readers,
        )
        await self._apply_sweep(sweep)
        written = {u.record.external_record_id for u in sweep.writes}
        self._unvouched |= (sweep.failed | (sweep.held - sweep.shown)) - written
        left = {r["externalRecordId"] for r in rows} - written - sweep.shown - sweep.held
        await self._withhold_left_behind(user, left, sweep)

    async def _withhold_left_behind(self, user: AppUser, external_ids: set[str], sweep: "_Sweep") -> None:
        """Records stored in the drive of an account linked anew that are not among its files, and that Box showed to nobody
        asked. The grants of its folders and its drive are given back, and must not reach them: each is cut from its place,
        with what is stored under it. Its own grants go too, unless someone who holds one could not be asked. Each is owed a
        read (``EventReconciler.owe_left_behind``), past ``LEFT_BEHIND_READS`` only what could not be asked about. When those
        cannot be owed, the account's restore is not complete, and the next run restores it again; not when they are too many
        and no ask failed, which would stay so: they keep their own grants until a full sync."""
        processor = self.data_entities_processor
        unanswered = sweep.failed | (sweep.unasked or set())
        here: dict[str, Record] = {}
        for external_id in sorted(external_ids):
            stored = await processor.get_record_by_external_id(self.connector_id, external_id, raise_on_error=True)
            if stored is not None:
                here[external_id] = stored
        gone = [r.id for external_id, r in here.items() if external_id not in unanswered]
        for start in range(0, len(gone), self.batch_size):
            await processor.remove_grants_from_records(gone[start:start + self.batch_size], self.connector_id)
        owed = here if len(here) <= LEFT_BEHIND_READS else {i: r for i, r in here.items() if i in unanswered}
        roots = {i: r for i, r in here.items() if r.parent_external_record_id not in here}
        await self._cut_from_their_place([r for i, r in roots.items() if i in owed], drive=user.source_user_id)
        await self._cut_from_their_place([r for i, r in roots.items() if i not in owed], leave=True, drive=user.source_user_id)
        if owed:
            reconciler = EventReconciler(self)
            listed = len(owed) <= LEFT_BEHIND_READS
            kept = listed and await reconciler.load()
            if kept:
                for i, r in owed.items():
                    reconciler.owe_left_behind(i, 'folder' if r.mime_type == MimeTypes.FOLDER.value else 'file')
                kept = await reconciler.save()
            again = (unanswered if listed else sweep.failed) & here.keys()
            self._read_complete = self._read_complete and (bool(kept) or not again)

    async def _cut_from_their_place(
        self, records: list[Record], *, leave: bool = False, drive: str | None = None, inherits: bool = False,
    ) -> None:
        """Written again to inherit nothing from the folder and the drive they are stored in; their own grants stay.
        ``leave``: nobody else is to be asked where they are, so they leave that folder too, or it would give them its
        readers again when it is written with what is stored in it. ``drive``: the one they name in this write, as the links
        to the drive a record is in stay when it names none (""). ``NO_DRIVE`` takes them out of it. ``inherits``: they still do."""
        batch = []
        for stored in records:
            record = await self.data_entities_processor.get_file_record_by_id(stored.id) or stored
            record.inherit_permissions = inherits
            if leave:
                record.parent_external_record_id, record.parent_record_type = None, None
            if drive is not None:
                record.external_record_group_id, record.record_group_type = drive or None, None
            record.adds_permissions, record.rewrite_permissions = True, False
            record.people_unknown = list(_STORED_PEOPLE)
            batch.append((record, []))
        for start in range(0, len(batch), self.batch_size):
            await self.data_entities_processor.on_new_records(batch[start:start + self.batch_size])

    async def _pipeshub_emails(self, *, everyone: bool = False) -> set[str]:
        """The emails of the active PipesHub users, lowercased; with ``everyone``, of every user of the org, active or not.
        A failed read raises: taken as an empty list, it would leave nobody to walk and no reader of anything."""
        processor = self.data_entities_processor
        users = await (processor.get_all_users if everyone else processor.get_all_active_users)(raise_on_error=True)
        return {u.email.lower() for u in users if u.email}

    async def in_pipeshub(self) -> set[str]:
        """The Box accounts of the active PipesHub users, found out once a run, after the user list. Only of these is all
        read that an account has: of anybody else's, PipesHub holds what its users see."""
        if self._in_pipeshub is None:
            active = await self._pipeshub_emails()
            self._in_pipeshub = {b for b, user in self._linked_users.items() if (user.email or '').lower() in active}
        return self._in_pipeshub

    async def _users_to_walk(self, users: list[AppUser], readers: set[str] | None = None) -> list[AppUser]:
        """The Box accounts a full sync walks: those of active PipesHub users (``readers``, read here when not given),
        never one that cannot sign in."""
        active_user_emails = await self._pipeshub_emails() if readers is None else readers
        return [
            user for user in users
            if user.email and user.email.lower() in active_user_emails and self._may_act_as(user.source_user_id)
        ]

    async def _reread_returning_accounts(
        self, users: list[AppUser], unwalked: dict[str, list[RecordGroup]], reached: frozenset[str] | set[str] = frozenset(),
    ) -> set[str]:
        """A full sync walks only PipesHub users. An account it does not walk, linked anew by this run or linked before
        without its own drive grant (left so by a read like this one cut short), has its stored records read again as
        it, as the incremental restore does: no walk lists what only it and the organization reach (a company link), and
        the hide step took those grants. What the walk wrote this run (``reached``) was read already. Its drive grant
        (its groups are in ``unwalked``) comes once that read is complete, so one cut short is read again by the next
        run. What a cut-short read did not get to is kept from the unlink, so the full sync stays complete: a record
        that always fails cannot keep every run a full sync. Returns the accounts read."""
        self._unplaced = []
        again = await self._linked_without_their_drive(full_sync=True)
        returning = [u for u in users if u.source_user_id in unwalked and u.source_user_id in self._newly_linked_ids | again]
        read: set[str] = set()
        if not returning:
            return read
        # Every PipesHub user, active or not, is a reader: one inactive now reads again once active. A failed read fails the run.
        readers = await self._pipeshub_emails(everyone=True)
        run_complete = self._read_complete
        try:
            for user in returning:
                if not self._may_act_as(user.source_user_id):
                    continue
                self._read_complete = True
                read.add(user.source_user_id)
                try:
                    stored = await self.data_entities_processor.get_records_owned_by(
                        self.connector_id, [user.email], [user.source_user_id],
                    )
                except Exception as e:
                    error_class.log_skipped_failure(
                        self.logger, "box.owned_records.read_failed", e, include_error_text=False,
                        source_user_id=user.source_user_id,
                    )
                    self._read_complete = False
                    kept_unread = False
                else:
                    kept_unread = await self._reread_owned_records(
                        user, readers, stored=[r for r in stored if r.get("externalRecordId") not in reached],
                    )
                if not self._read_complete:
                    run_complete = run_complete and kept_unread
                    self._accounts_unread |= {user.source_user_id}
                    self.logger.warning(
                        "The read of a returning Box account was cut short; the next run reads it again",
                        extra={"source_user_id": user.source_user_id},
                    )
                    continue
                if not self._may_act_as(user.source_user_id):
                    continue
                try:
                    await self.data_entities_processor.on_new_record_groups(
                        [(g, self._drive_owner(user)) for g in unwalked[user.source_user_id]]
                    )
                except Exception as e:
                    # The next run finds it still without its drive grant and reads it again.
                    self._accounts_unread |= {user.source_user_id}
                    error_class.log_failure(
                        self.logger, "box.drive_grant.write_failed", e, include_error_text=False, source_user_id=user.source_user_id,
                    )
        finally:
            self._read_complete = run_complete
        return read

    async def _withhold_hidden_content(self) -> None:
        """After a complete user list, take every grant off the content of the owners Box hides from their collaborators:
        inactive owners not kept available. Read again from every complete list, since that setting can change with no
        event; a run that finds nothing left to take changes nothing. The content comes back when the owner is linked
        anew (``_restore_newly_linked``)."""
        if self._user_list_complete and self._hidden_owners:
            await self._withhold_content_of(self._hidden_owners)

    async def _withhold_content_of(self, owners: dict[str, str]) -> None:
        """Take every grant off these owners' stored content (Box id to login), found by its stored owner and by the
        owner's drive. The drive also holds what was written before owners were stored."""
        try:
            removed = await self.data_entities_processor.remove_grants_on_records_owned_by(
                self.connector_id, sorted(login for login in owners.values() if login), sorted(owners),
            )
        except Exception as e:
            # Tried again on the next complete list, which names the same owners.
            error_class.log_failure(self.logger, "box.hidden_content.withhold_failed", e, include_error_text=False)
            return
        if removed:
            self.logger.info(
                "Took the grants off the content of inactive Box owners that Box hides from collaborators",
                extra={"owners": len(owners), "grants_removed": removed},
            )

    def _owner_edges_path(self) -> str:
        # In the KV store, not a sync point: a full sync deletes every sync point first.
        return f"/services/connectors/{self.connector_id}/box_owner_edges_complete"

    def _hold_told_path(self) -> str:
        # In the KV store, not a sync point, for the same reason as the marker above.
        return f"/services/connectors/{self.connector_id}/box_withdrawal_hold_told"

    async def _hold_told(self) -> bool | None:
        """Whether the owner was told of the hold in progress; None when that cannot be read, so nobody is told twice. A
        note this process could not save stands in for the stored one."""
        try:
            told = await self.config_service.get_config(
                self._hold_told_path(), use_cache=False, keep_in_cache=False, raise_on_error=True,
            )
        except Exception as e:
            error_class.log_failure(self.logger, "box.accounts.hold_notice_read_failed", e, include_error_text=False)
            return None
        if self._hold_told_unsaved is not None:
            return self._hold_told_unsaved
        return isinstance(told, dict) and told.get("told") is True

    async def _note_hold_told(self, *, told: bool) -> None:
        try:
            note = {"told": told, "at": get_epoch_timestamp_in_ms()}
            saved = await self.config_service.update_config(self._hold_told_path(), lambda _current: note, keep_in_cache=False)
        except Exception as e:
            error_class.log_failure(self.logger, "box.accounts.hold_notice_write_failed", e, include_error_text=False)
            saved = False
        if saved:
            self._hold_told_unsaved = None
            return
        # Kept here, so this process tells the owner once; a new process while the store refuses writes tells once more.
        self._hold_told_unsaved = told
        self.logger.warning("Could not note whether the owner was told of the Box withdrawal hold")

    async def _owner_edges_complete(self) -> bool:
        """Whether a full sync on this version ran to the end with the platform's unlink after it, so every stored record
        was written by it, with its stored owner, or is gone. A failed read counts as not yet."""
        try:
            marker = await self.config_service.get_config(
                self._owner_edges_path(), use_cache=False, keep_in_cache=False, raise_on_error=True,
            )
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.owner_edges.read_failed", e, include_error_text=False)
            return False
        return isinstance(marker, dict) and marker.get("complete") is True

    async def full_sync_unlinked(self) -> None:
        """The platform's full sync ran to the end and unlinked every node it did not see. Each stored record was written
        by that run, with its stored owner, or is gone, unless the run kept some unread (``_keep_records``): one of those
        may name no owner, or one Box has since changed, so hiding that owner would not find it. Only a run that kept
        none is noted, once, for ``_settle_owner_edges``; until then a run that hides owners still asks for a full sync.
        The changes owed since before its walk are settled by it (``EventReconciler.settle_older``), but for those of the
        items it kept because Box did not answer for them."""
        reconciler = EventReconciler(self)
        if await reconciler.load():
            reconciler.settle_older(self._full_walk_started_at, self._unanswered)
            await reconciler.save()
        if self._kept_unread_this_run:
            self.logger.info("box.owner_edges.not_noted_records_kept")
            return
        try:
            note = {"complete": True, "at": get_epoch_timestamp_in_ms()}
            saved = await self.config_service.update_config(self._owner_edges_path(), lambda _current: note, keep_in_cache=False)
        except Exception as e:
            error_class.log_failure(self.logger, "box.owner_edges.write_failed", e, include_error_text=False)
            saved = False
        if not saved:
            self.logger.warning("Could not note that every stored Box record has its owner; the next full sync notes it")

    async def _settle_owner_edges(self, *, full_sync: bool) -> None:
        """Hiding finds an owner's records by stored owner and by drive; a record written before owners were stored and
        outside its owner's drive has neither, and only a platform full run's unlink removes one Box no longer shows.
        So until such a run has ended (``full_sync_unlinked``), a run that hides owners asks for one. A run that does
        not see a record cannot prove it has an owner, so no other run notes it. A platform full run never asks: its
        own unlink follows, and the platform retries an incomplete one itself."""
        if not self._user_list_complete or not self._hidden_owners or (full_sync and not self._read_complete):
            return
        if self.data_entities_processor.full_sync_running(self.connector_id) is True:
            return
        if await self._owner_edges_complete():
            return
        try:
            asked = await self.data_store_provider.graph_provider.update_node(
                self.connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.PENDING_FULL_SYNC: True},
            )
        except Exception as e:
            # Asked again by the next run that hides an owner.
            error_class.log_failure(self.logger, "box.full_sync.request_failed", e, include_error_text=False)
            return
        if not asked:
            self.logger.warning("Could not ask for a full sync for hidden Box owners; the next run that hides one asks again")
            return
        self.logger.info(
            "Asked for a full sync: some stored Box records may not name their owner, so hiding an owner's content needs one",
            extra={"owners_hidden": len(self._hidden_owners)},
        )

    async def _linked_without_their_drive(self, *, full_sync: bool = False) -> frozenset:
        """Accounts linked before this run that hold no grant on their own drive: a restore that was cut short gives it
        back only once it completes, so these are restored again."""
        if not self._linked_before:
            return frozenset()
        try:
            grantees = await self.data_entities_processor.get_record_group_grantees(self.connector_id, sorted(self._linked_before))
        except Exception as e:
            # Nobody is restored again this run; the next run reads it again. A full sync that cannot tell whose records
            # are owed a read unlinks nothing.
            error_class.log_skipped_failure(self.logger, "box.drive_grants.read_failed", e, include_error_text=False)
            if full_sync:
                self._read_complete = False
            return frozenset()
        return frozenset(
            box_id for box_id, user_ids in self._linked_before.items() if not user_ids & set(grantees.get(box_id) or ())
        )

    async def _owed_a_restore(self, walked: set[str], checkpoint: WalkCheckpoint) -> frozenset[str]:
        """The walked accounts a full sync restores as the incremental path does (``_restore_newly_linked``): those linked
        anew, or linked without their own drive grant, when the walk resumes a generation, or no unlink follows it. A walk
        that resumes skips the roots an earlier run of it finished, some of them at these accounts' roots, read while they
        were away; and it leaves what it does not see as it is, which only an unlink takes. Their drive grant comes once
        the restore is complete, so one cut short is restored again by the next run."""
        if not checkpoint.completed_roots and (
            not self._linked_before or self.data_entities_processor.full_sync_running(self.connector_id) is True
        ):
            return frozenset()
        owed = self._newly_linked_ids | await self._linked_without_their_drive(full_sync=True)
        return frozenset(walked & owed)

    async def _restore_newly_linked(self, users: list[AppUser], *, only: frozenset[str] | None = None) -> None:
        """Give each account linked anew, back from inactive or new, what its withdrawal took. Its groups are written first
        without its own grant, then it is read: an active PipesHub user's root is walked as it, which writes the grants of
        every item it sees and owns (all of an owner's content is under its root); any other account's stored records are
        read again as it, which gives its collaborators back what the hide step took and writes nothing of its own that no
        PipesHub user reads. Its grant on its drive comes last, once that read is complete, so an account linked without it
        is restored again by the next run. Each account's read state is kept apart from the event batch's. ``only``: these
        accounts (a full sync's, ``_owed_a_restore``)."""
        owed = only if only is not None else self._newly_linked_ids | await self._linked_without_their_drive()
        returning = [u for u in users if u.source_user_id in owed]
        if not returning:
            return
        try:
            active = await self._pipeshub_emails()
            # Every PipesHub user, active or not, is a reader: one inactive now reads again once active.
            readers = await self._pipeshub_emails(everyone=True)
        except Exception as e:
            # Nobody is restored this run: none of them holds its drive grant yet, so the next run restores them.
            error_class.log_skipped_failure(self.logger, "box.account_restore.users_read_failed", e, include_error_text=False)
            self._accounts_unread |= {u.source_user_id for u in returning}
            return
        walked = {u.source_user_id for u in returning if u.email and u.email.lower() in active and self._may_act_as(u.source_user_id)}
        run_complete = self._read_complete
        try:
            for user in returning:
                self._read_complete = True
                try:
                    groups = await self._drive_groups(user)
                    if groups is None:
                        if not self._read_complete:
                            self._accounts_unread |= {user.source_user_id}
                        continue
                    # None keeps the stored grants: a withdrawn account has none left on them.
                    await self.data_entities_processor.on_new_record_groups([(g, None) for g in groups])
                    if user.source_user_id in walked:
                        await self._run_sync_for_user(user, readers)
                        # It read the account's whole root: an owner walk owed for the account settles with it.
                        self._owner_walks[user.source_user_id] = (
                            self._read_complete and self._may_act_as(user.source_user_id)
                        )
                    else:
                        await self._reread_owned_records(user, readers)
                    if self._read_complete and self._may_act_as(user.source_user_id) and await self._expiries.flush():
                        await self.data_entities_processor.on_new_record_groups([(g, self._drive_owner(user)) for g in groups])
                        continue
                except Exception as e:
                    error_class.log_skipped_failure(
                        self.logger, "box.account_restore.failed", e, include_error_text=False, source_user_id=user.source_user_id,
                    )
                self._accounts_unread |= {user.source_user_id}
                self.logger.warning(
                    "The read restoring a Box account linked anew was cut short; the next run restores it again",
                    extra={"source_user_id": user.source_user_id},
                )
        finally:
            self._read_complete = run_complete

    @staticmethod
    def _read_in_pipeshub(update: RecordUpdate, readers: set[str]) -> bool:
        """Whether a record read again as an account outside PipesHub names a reader in PipesHub in its own grants: a
        PipesHub user, or a group or the organization (whose members are not looked up)."""
        for p in update.new_permissions or []:
            if p.entity_type in (EntityType.GROUP, EntityType.ORG):
                return True
            if p.entity_type == EntityType.USER and (p.email or "").lower() in readers:
                return True
        return False

    @classmethod
    def _folders_read_in_pipeshub(cls, folders: list[RecordUpdate], readers: set[str]) -> set[str]:
        """The folders, of those read again, that a reader in PipesHub reads: by their own grants, or through a folder
        above them among these, whose grants Box passes down to everything inside it."""
        inside: dict[str, list[RecordUpdate]] = {}
        for folder in folders:
            inside.setdefault(folder.record.parent_external_record_id or "", []).append(folder)
        read: set[str] = set()
        todo = [folder for folder in folders if cls._read_in_pipeshub(folder, readers)]
        while todo:
            folder = todo.pop()
            if folder.record.external_record_id not in read:
                read.add(folder.record.external_record_id)
                todo.extend(inside.get(folder.record.external_record_id, []))
        return read

    def _can_read_as(self, box_id: str | None) -> bool:
        """An account this run may send As-User for: linked, and not found unable to sign in."""
        return bool(box_id) and not self._sign_in_refused and box_id in self._linked_users and self._may_act_as(box_id)

    async def _grantees_of(
        self, item_id: str, *, held: set[str] | None = None, unasked: set[str] | None = None, above: bool = False,
    ) -> list[str] | None:
        """The linked accounts a sweep may ask about a stored record (``_grant_holders``), at most SWEEP_GRANTEES of them
        in Box-id order. None when the graph could not be read. With ``unasked``: at most MOVED_GRANTEES, and the item goes
        into it when these are not all who hold a grant."""
        holders = await self._grant_holders(item_id, held=held, unasked=unasked, above=above)
        if holders is None:
            return None
        if unasked is not None and len(holders) > MOVED_GRANTEES:
            unasked.add(item_id)
        return sorted(holders, key=lambda b: (len(b), b))[:SWEEP_GRANTEES if unasked is None else MOVED_GRANTEES]

    async def _grant_holders(
        self, item_id: str, *, held: set[str] | None = None, unasked: set[str] | None = None, above: bool = False,
    ) -> set[str] | None:
        """The linked accounts holding a grant on a stored record or on a folder of its drive above it: users with one of
        their own (``above``: on a folder above it too), and the members of groups with one (by this run's group lists).
        None when the graph could not be read. With ``held``: when a group holds a grant and, unlicensed, no group's
        members were read, the item goes into ``held`` (kept unless someone shows it), and the user grantees are still
        answered. With ``unasked``: when a group holds a grant whose members this run did not read, the item goes into it."""
        processor = self.data_entities_processor
        try:
            record = await processor.get_record_by_external_id(self.connector_id, item_id)
            if record is None:
                return set()
            users = await processor.get_users_with_permission_to_node(
                record.id, CollectionNames.RECORDS.value, raise_on_error=True,
            )
            groups: set[str] = set()
            node = record
            for _ in range(SWEEP_FOLDER_HOPS):
                groups |= {
                    str(g.source_user_group_id or "")
                    for g in await processor.get_groups_with_permission_to_node(
                        node.id, CollectionNames.RECORDS.value, raise_on_error=True,
                    )
                }
                parent = None
                if node.parent_external_record_id:
                    parent = await processor.get_record_by_external_id(self.connector_id, node.parent_external_record_id)
                # A folder of another drive lends no audience (the processor's rule).
                if parent is None or (parent.external_record_group_id or None) != (node.external_record_group_id or None):
                    break
                node = parent
                if above:
                    users = [*users, *await processor.get_users_with_permission_to_node(
                        node.id, CollectionNames.RECORDS.value, raise_on_error=True,
                    )]
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.sweep.grantees_read_failed", e, include_error_text=False)
            return None
        if held is not None and groups and await self._copies_no_source_access():
            held.add(item_id)
        if unasked is not None and any(g and g not in self._group_members for g in groups):
            unasked.add(item_id)
        by_login = {(u.email or "").lower(): box_id for box_id, u in self._linked_users.items() if u.email}
        found = {by_login[e] for u in users if (e := (getattr(u, "email", None) or "").lower()) in by_login}
        for group_id in groups:
            found.update(m for m in self._group_members.get(group_id, ()) if m in self._linked_users)
        return found

    async def _linked(self, records: Iterable[Record]) -> set[str]:
        """The ids of those of these records with a link of their own (``_LINKS``), in one read. One a full sync unlinked has none,
        and keeps its node with the ids of its folder and its drive: it is gone from Box, or nobody's in PipesHub."""
        return await self.data_store_provider.graph_provider.keys_with_edges(
            CollectionNames.RECORDS.value, [r.id for r in records], match=_LINKS,
        )

    async def _read_as(self, box_id: str, item_id: str, *, is_folder: bool, ds: BoxDataSource | None = None) -> BoxResponse:
        if ds is None and (box_id, item_id) in self._item_reads:
            # A walk of this run already read it as this account, with these fields and more, and no event has named
            # it since (``_forget_reads``): not read twice.
            return self._item_reads[(box_id, item_id)]
        view = ds or self.data_source.for_user(box_id)
        if is_folder:
            response = await view.folders_get_folder_by_id(item_id, fields=ITEM_FIELDS)
        else:
            response = await view.files_get_file_by_id(item_id, fields=item_fields())
        if response.success:
            self._answered_as = box_id
        return response

    def _forget_reads(self, item_ids: Iterable[str]) -> None:
        """The event stream named these items, so Box may have moved, re-owned or trashed them after a walk of this run
        read them: what this run kept of them, and of what its reads placed under them, is not used again. The next
        ask reads them afresh."""
        named = {str(i) for i in item_ids if i}
        if not named:
            return

        def under(response: BoxResponse) -> bool:
            entries = (self._to_dict(response.data).get('path_collection') or {}).get('entries') or []
            return any(str(p.get('id')) in named for p in entries)

        for key in [k for k, r in self._item_reads.items() if k[1] in named or under(r)]:
            del self._item_reads[key]
        for key in [k for k, (_, path, _) in self._owner_reads.items() if k[1] in named or named & set(path or ())]:
            del self._owner_reads[key]
        for item_id in [i for i, (place, _) in self._seen.items()
                        if i in named or (place is not None and named & set(place.parents))]:
            del self._seen[item_id]
        self._owner_view_failed = {pair for pair in self._owner_view_failed if pair[0] not in named}

    async def _read_stored_item(
        self, user: AppUser, item_id: str, *, is_folder: bool, ds: BoxDataSource, sweep: "_Sweep | None",
        answered: set[str] | None = None,
    ) -> tuple[dict | None, str]:
        """A stored item as Box shows it now, and the Box id that read it; no entry when it was not read. Box's final
        answer for it (403, 404, the trash) puts it into ``answered``.

        Outside a sweep it is read as ``user`` alone. A sweep asks for it as its owner as far as this run knows first (an
        owner the walk saw it under), then as ``user``, its stored owner, then as the linked accounts holding a grant on
        it (``_grantees_of``), each only when the app can act as it; the first that sees it gives the entry. A 403 or
        404 says that one identity does not see it, and Box's trash signal that nobody does. An ask that fails
        otherwise (a 5xx, a 429 after its retries, a timeout, an account Box refuses to act as) does not end the asking;
        when nobody shows the item, it goes into ``sweep.failed``."""
        stored_owner = user.source_user_id
        seen = sweep.owner_seen(item_id) if sweep is not None else None
        order = [seen] if seen and seen != stored_owner and self._can_read_as(seen) else []
        order.append(stored_owner)
        failed = False
        grantees_asked = sweep is None
        n = 0
        while True:
            if n == len(order):
                if grantees_asked:
                    break
                grantees_asked = True
                grantees = await self._grantees_of(item_id, held=sweep.held, unasked=sweep.unasked)
                if grantees is None:
                    failed = True
                    break
                order += [g for g in grantees if g not in order]
                continue
            box_id = order[n]
            n += 1
            if box_id != stored_owner and not self._can_read_as(box_id):
                if sweep is not None and sweep.unasked is not None and box_id in self._refused_ids:
                    sweep.unasked.add(item_id)
                continue
            if box_id == stored_owner and not self._may_act_as(box_id):
                continue
            if sweep is not None and sweep.unasked is not None and box_id != stored_owner and not self._asks_where():
                sweep.unasked.add(item_id)
                break
            response = await self._read_as(box_id, item_id, is_folder=is_folder, ds=ds if box_id == stored_owner else None)
            owner_asked = box_id in (seen, stored_owner)
            if response.success:
                entry = self._to_dict(response.data)
                if entry.get('item_status') == 'trashed':
                    if answered is not None:
                        answered.add(item_id)
                    if sweep is not None and owner_asked:
                        sweep.trashed_by_owner.add(item_id)
                    return None, box_id
                return (entry or None), box_id
            if self._refused_as_user(response):
                await self._settle_refused_as_user(self._linked_users.get(box_id) or user, response)
                if sweep is None and not self._may_act_as(box_id) and box_id not in self._cannot_sign_in_ids:
                    # Read as this account alone, which is refused: what it owns was not read.
                    self._read_complete = False
                failed = True
                continue
            if self._is_final_answer(response):
                if sweep is None or (response.status == 404 and response.code == 'trashed'):
                    # Box names the trash to everyone who could see the item.
                    if answered is not None:
                        answered.add(item_id)
                    if sweep is not None and owner_asked and response.code == 'trashed':
                        sweep.trashed_by_owner.add(item_id)
                    return None, box_id
                continue
            if sweep is None or self._is_sign_in_refusal(response):
                self._mark_read_incomplete(response)
                if sweep is not None:
                    sweep.failed.add(item_id)
                return None, box_id
            failed = True
        if sweep is not None and failed:
            sweep.failed.add(item_id)
        return None, stored_owner

    async def _reread_item(
        self, user: AppUser, item_id: str, *, is_folder: bool, ds: BoxDataSource, sweep: "_Sweep | None" = None,
        answered: set[str] | None = None,
    ) -> RecordUpdate | None:
        """One stored item read again (``_read_stored_item``), as the update to write, or None when it was not read. It
        goes into ``answered`` when Box answered it: with the item, or with a final answer (403, 404), which leaves it to
        a full sync's unlink, as an item no walk sees.

        Box re-owns what moves into another account's folder. An item read with another owner than the one who read it
        is read again as that owner when the app can act as it, which gives its place and its collaborators; otherwise
        its place in that owner's tree is unknown, so it leaves the folder it was stored under. In a full walk's sweep it goes
        into the nearest ``placed`` folder above it, whoever reads it: one that is not stored would lend it nothing."""
        entry, reader = await self._read_stored_item(user, item_id, is_folder=is_folder, ds=ds, sweep=sweep, answered=answered)
        if not entry:
            return None
        if sweep is not None:
            sweep.shown.add(item_id)
        owner = str((entry.get('owned_by') or {}).get('id') or '')
        if owner and owner != reader and self._can_read_as(owner):
            response = await self._read_as(owner, item_id, is_folder=is_folder)
            if response.success and (moved := self._to_dict(response.data)) and moved.get('item_status') != 'trashed':
                entry, reader = moved, owner
            elif self._refused_as_user(response):
                await self._settle_refused_as_user(self._linked_users[owner], response)
            elif not self._is_final_answer(response) and (sweep is None or self._is_sign_in_refusal(response)):
                # In a sweep, the entry the asker read is written all the same.
                self._mark_read_incomplete(response)
        reader_user = user if reader == user.source_user_id else self._linked_users.get(reader, user)
        view = ds if reader == user.source_user_id else self.data_source.for_user(reader)
        listing = None
        above = [str(p.get('id')) for p in (entry.get('path_collection') or {}).get('entries') or []]
        nearest = next((i for i in reversed(above) if sweep is not None and i in sweep.placed), None)
        if owner and owner != reader:
            # Held for a group whose members were not read (unlicensed): its stored place, and what it inherits
            # there, stay until a licensed run reads them, as for an event's grantee read.
            parent = KEEP_PARENT if sweep is not None and item_id in sweep.held else nearest
            listing = Listing(parent, (), await self._read_entry_acl(entry, ds=view))
        elif nearest:
            listing = Listing(nearest, None, await self._read_entry_acl(entry, ds=view))
        update = await self._process_box_entry(
            entry=entry, user_id=reader, user_email=reader_user.email, record_group_id=reader, ds=view, listing=listing,
        )
        if update and answered is not None:
            answered.add(item_id)
        return update

    @staticmethod
    def _folders_unverified(folders: list[RecordUpdate], stored: list[str], answered: set[str]) -> set[str]:
        """The account's stored folders whose grants this read cannot vouch for: those Box did not answer, those whose
        collaborator list came back in part, and every folder Box now has under one of them."""
        unverified = {f for f in stored if f not in answered}
        unverified |= {f.record.external_record_id for f in folders if not f.record.rewrite_permissions}
        inside: dict[str, list[str]] = {}
        for folder in folders:
            inside.setdefault(folder.record.parent_external_record_id or "", []).append(folder.record.external_record_id)
        todo = list(unverified)
        while todo:
            for child in inside.get(todo.pop(), []):
                if child not in unverified:
                    unverified.add(child)
                    todo.append(child)
        return unverified

    async def _reread_owned_records(
        self, user: AppUser, readers: set[str], *, stored: list[dict] | None = None,
        sweep: "_Sweep | None" = None, owner_reads: bool = False,
    ) -> bool:
        """Read again as their owner the stored records this account owns, found by stored owner or by its drive, and
        write the ones a reader in PipesHub reads: by their own grants or through a folder written here. Box names
        every grant the others have, and none is a PipesHub reader's: their stored grants go, and they are not written,
        so a full sync unlinks those no walk sees, as it would without this read. One that moved (another folder, or
        another owner's drive) is written where it is now, or it would go on inheriting what it left. Outside a sweep,
        one it cannot decide (its collaborator list read in part, or under a folder of the account whose grants it
        cannot vouch for) stays at its stored place with what it inherits there; a whole list of its own grants is still
        applied by the rule above, and it is written only at its stored place (``_keep_stored_place``). A read cut short
        keeps what it did not get to, and what it could not decide, from a full sync's unlink (``_keep_unread``).
        ``stored``: only these records (read here when not given). ``owner_reads``: the owner is a PipesHub user, who
        reads through its drive the records it still owns. ``sweep``: asked about by the sweep's rule, whoever the app can act as, and nothing written here:
        the sweep writes once every read is in (``_apply_sweep``) and keeps what an ask failed for. Whether nothing it
        left unread can be lost: False when it could not tell which records those are, or keep them."""
        if stored is None:
            try:
                stored = await self.data_entities_processor.get_records_owned_by(
                    self.connector_id, [user.email], [user.source_user_id],
                )
            except Exception as e:
                error_class.log_skipped_failure(
                    self.logger, "box.owned_records.read_failed", e, include_error_text=False, source_user_id=user.source_user_id,
                )
                self._read_complete = False
                return False
        folders = [r["externalRecordId"] for r in stored if r.get("mimeType") == MimeTypes.FOLDER.value and r.get("externalRecordId")]
        files = [r["externalRecordId"] for r in stored if r.get("mimeType") != MimeTypes.FOLDER.value and r.get("externalRecordId")]
        if not folders and not files:
            return True
        writes: list[RecordUpdate] = []
        ungranted: list[str] = []
        answered: set[str] = set()
        undecided: dict[str, str | None] = {}                          # external id -> its parent in Box
        accounted = True

        def still_owned(update: RecordUpdate) -> bool:
            return not update.record.owners or any(o.source_id == user.source_user_id for o in update.record.owners)

        def readable_as_owner() -> bool:
            # Outside a sweep every read is the owner's; a sweep asks whoever it can for each record.
            return sweep is not None or self._may_act_as(user.source_user_id)

        async def flush() -> None:
            await self._write_rereads(writes, ungranted)
            writes.clear()
            ungranted.clear()

        # A platform full run's unlink follows this read: one that moved and that nobody in PipesHub reads is left to it,
        # as one no walk sees, and is written where it is now only if the run ends without an unlink.
        unlinks_next = sweep is None and self.data_entities_processor.full_sync_running(self.connector_id) is True

        async def settle(update: RecordUpdate, *, read: bool, decided: bool = True, hold: bool = False) -> None:
            if not decided:
                undecided[update.record.external_record_id] = update.record.parent_external_record_id
                # What it inherits stays as stored, but a whole list of its own grants is applied, so a share Box removed
                # goes. It is written at its stored place: elsewhere it would take on grants the read cannot vouch for.
                if not update.record.rewrite_permissions or (read and not await self._keep_stored_place(update)):
                    return
            if read:
                writes.append(update)
            elif decided and await self._moved_since_stored(update.record):
                if unlinks_next:
                    self._moved_left_to_unlink.append(update)
                    if update.record.rewrite_permissions:
                        ungranted.append(update.record.id)
                else:
                    # No unlink follows: written where it is now, or it would go on inheriting what it left.
                    writes.append(update)
            elif update.record.rewrite_permissions:
                # Only when Box listed every grant: a list read in part says nothing about who may read it.
                ungranted.append(update.record.id)
            if sweep is None and not hold and (len(writes) >= self.batch_size or len(ungranted) >= self.batch_size):
                await flush()

        try:
            # Unlicensed, no collaborator is read, so who reads a record is unknown: each is written (its content
            # updated, its stored grants kept by the processor), never left to the unlink as read by nobody.
            unread_acl = await self._copies_no_source_access()
            ds = self.data_source.for_user(user.source_user_id)
            # Every folder first: whether one is read in PipesHub can depend on the folders above it.
            read_folders: list[RecordUpdate] = []
            for item_id in folders:
                if not readable_as_owner():
                    break
                if update := await self._reread_item(user, item_id, is_folder=True, ds=ds, sweep=sweep, answered=answered):
                    read_folders.append(update)
            # Written under a folder whose grants it cannot vouch for, a record would take on those grants. A sweep
            # writes what Box shows to whoever it asked, as the walk does under a folder whose list came back in part.
            unverified = set() if sweep is not None else self._folders_unverified(read_folders, folders, answered)
            self._unvouched |= unverified
            folders_read = self._folders_read_in_pipeshub(read_folders, readers)
            if owner_reads or unread_acl:
                folders_read |= {u.record.external_record_id for u in read_folders if unread_acl or still_owned(u)}
            for update in self._parents_first(read_folders):
                await settle(update, read=update.record.external_record_id in folders_read,
                             decided=update.record.external_record_id not in unverified, hold=True)
            shown = {u.record.external_record_id for u in read_folders}
            folder_writes: list[RecordUpdate] = []
            if sweep is None:
                # What a folder gives its readers comes last, once everything stored in it was asked about.
                folder_writes, writes[:] = list(writes), []
                await flush()
            for item_id in files:
                if not readable_as_owner():
                    break
                if update := await self._reread_item(user, item_id, is_folder=False, ds=ds, sweep=sweep, answered=answered):
                    shown.add(item_id)
                    await settle(update, read=unread_acl or (owner_reads and still_owned(update))
                                 or self._read_in_pipeshub(update, readers)
                                 or update.record.parent_external_record_id in folders_read,
                                 decided=sweep is not None or (bool(update.record.rewrite_permissions)
                                                               and update.record.parent_external_record_id not in unverified))
            if sweep is not None:
                sweep.writes += writes
                sweep.ungranted += ungranted
                return True
            if not unlinks_next:
                # It saves marks, and with them the end dates read so far, those of the folders not written yet among them.
                with self._expiries.records_unwritten():
                    await self._settle_left_behind(
                        user, readers, [r for r in stored if r.get("externalRecordId") in answered - shown],
                        _Sweep(lambda _: None, unasked=set()))
                await self._keep_unread_from_readers(user, {*folders, *files} - answered)
            writes[:0] = folder_writes
            await flush()
        except Exception as e:
            error_class.log_skipped_failure(
                self.logger, "box.owned_records.reread_failed", e, include_error_text=False, source_user_id=user.source_user_id,
            )
            if sweep is not None:
                # None of these is written: the full sync in progress keeps them.
                sweep.failed.update(folders + files)
                return True
            self._mark_read_incomplete(e)
            accounted = False
        if accounted and not self._read_complete:
            accounted = await self._keep_unread(
                user, [*(i for i in (*folders, *files) if i not in answered), *undecided], placed=undecided,
            )
        return accounted

    async def _keep_unread_from_readers(self, user: AppUser, external_ids: set[str]) -> None:
        """Stored records of an account linked anew that Box did not answer for: one nobody reads now is not given back by the
        folder it is stored in until the next run has asked about it. One that someone reads keeps what it has."""
        unread = []
        for external_id in sorted(external_ids):
            stored = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, external_id, raise_on_error=True,
            )
            unnamed: set[str] = set()
            if stored is not None and await self._grantees_of(external_id, unasked=unnamed) == [] and not unnamed:
                unread.append(stored)
        await self._cut_from_their_place(unread, drive=user.source_user_id)

    async def _keep_stored_place(self, update: RecordUpdate) -> bool:
        """Whether a record the re-read cannot place may be written at its stored place, which the record is set to: Box
        has it there, or Box moved it and the run unlinks nothing, so it stays there as a move with no event leaves it.
        A platform full run writes no record Box moved, so its unlink takes it unless a walk sees it; it is set aside for
        ``_write_unplaced``, in case the run ends without an unlink. A failed read raises."""
        stored = await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, update.record.external_record_id, raise_on_error=True,
        )
        if stored is None:
            return False
        if stored.parent_external_record_id != update.record.parent_external_record_id:
            update.record.parent_external_record_id = stored.parent_external_record_id
            update.record.parent_record_type = stored.parent_record_type
            update.record.path = await self._stored_path(stored)
            if self.data_entities_processor.full_sync_running(self.connector_id) is True:
                self._unplaced.append(update)
                return False
        return True

    async def _write_unplaced(self) -> None:
        """At the end of a platform full run, what ``_keep_stored_place`` set aside: a run that ends incomplete unlinks
        nothing, so each is written at its stored place with its own grants, as a run that unlinks nothing writes it. A
        complete run leaves them to its unlink (or, should its coverage still end incomplete, to the end-of-run step,
        ``_place_what_the_run_could_not_vouch_for``), except one whose own list Box gave in full names the organization or a
        group: no walk lists such a record (a company link, a group share), so left to the unlink it would not come back
        once the fault is over. It is written at the top with only its own grants: Box's place is under a folder the
        read could not vouch for, whose stale grants it would take on there. The sweep puts it back in Box's folder once
        an ask about it succeeds. A failed write leaves the run incomplete, so nothing is unlinked."""
        unplaced, self._unplaced = self._unplaced, []
        # The walk's coverage counts too: a walk not finished, or a place it could not confirm, also stops the unlink.
        if unplaced and self.full_sync_coverage().complete:
            self._unplaced = [u for u in unplaced if not self._opened_beyond_users(u)]
            unplaced = [u for u in unplaced if self._opened_beyond_users(u)]
            for update in unplaced:
                update.record.parent_external_record_id = None
                update.record.parent_record_type = None
        try:
            for start in range(0, len(unplaced), self.batch_size):
                await self.data_entities_processor.on_new_records(
                    [(u.record, u.new_permissions or []) for u in unplaced[start:start + self.batch_size]]
                )
        except Exception as e:
            error_class.log_failure(self.logger, "box.owned_records.unplaced_write_failed", e, include_error_text=False)
            self._mark_read_incomplete(e)

    @staticmethod
    def _opened_beyond_users(update: RecordUpdate) -> bool:
        """Whether a record's own list, read in full, names the organization (a company link) or a group."""
        return bool(update.record.rewrite_permissions) and any(
            p.entity_type in (EntityType.ORG, EntityType.GROUP) for p in update.new_permissions or []
        )

    async def _keep_unread(self, user: AppUser, external_ids: list[str], *, placed: dict[str, str | None] | None = None) -> bool:
        """The stored records a cut-short re-read did not get to, or could not decide, kept from a full sync's unlink: their
        state is unknown, so they keep the access they have until the next run reads the account again. Only a platform
        full run unlinks, so another run has nothing to keep. One Box now has under another parent (``placed``: external id
        to its parent in Box) is not kept: its stored place would pass that place's grants on past the unlink. Whether
        every one to keep was kept."""
        if not external_ids or self.data_entities_processor.full_sync_running(self.connector_id) is not True:
            return True
        kept = []
        try:
            for external_id in external_ids:
                record = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, external_id, raise_on_error=True,
                )
                if record is not None and (placed is None or external_id not in placed
                                           or record.parent_external_record_id == placed[external_id]):
                    kept.append(record.id)
        except Exception as e:
            error_class.log_skipped_failure(
                self.logger, "box.owned_records.keep_failed", e, include_error_text=False, source_user_id=user.source_user_id,
            )
            return False
        self._keep_records(kept)
        return True

    def _keep_records(self, record_ids: list[str]) -> None:
        """Keep stored records from the unlink of the full sync in progress without writing them."""
        if record_ids and self.data_entities_processor.full_sync_running(self.connector_id) is True:
            self._kept_unread_this_run = True
        self.data_entities_processor.note_kept_records(self.connector_id, record_ids)

    async def _write_rereads(self, writes: list[RecordUpdate], ungranted: list[str]) -> None:
        """Records read again, written parents first, then the grants Box no longer lists taken. The processor links a
        record to the folder above it only when that folder is in the record's drive as the record is written, and does
        not link it again when the folder joins later."""
        ordered = self._parents_first(writes)
        for start in range(0, len(ordered), self.batch_size):
            await self.data_entities_processor.on_new_records(
                [(u.record, u.new_permissions or []) for u in ordered[start:start + self.batch_size]]
            )
        for start in range(0, len(ungranted), self.batch_size):
            await self.data_entities_processor.remove_grants_from_records(ungranted[start:start + self.batch_size], self.connector_id)

    @staticmethod
    def _parents_first(updates: list[RecordUpdate]) -> list[RecordUpdate]:
        """The updates, each folder before what it holds among them."""
        by_id = {u.record.external_record_id: u for u in updates}

        def depth(update: RecordUpdate) -> int:
            n, parent, seen = 0, update.record.parent_external_record_id, set()
            while parent in by_id and parent not in seen:
                seen.add(parent)
                n, parent = n + 1, by_id[parent].record.parent_external_record_id
            return n

        return sorted(updates, key=depth)

    async def _moved_since_stored(self, record: Record) -> bool:
        """Whether a stored record read again sits elsewhere than stored: in another folder, or in another owner's
        drive (Box re-owns what moves into someone else's folder)."""
        try:
            stored = await self.data_entities_processor.get_record_by_external_id(self.connector_id, record.external_record_id)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.owned_records.lookup_failed", e, include_error_text=False)
            self._read_complete = False
            return False
        return stored is not None and (
            stored.parent_external_record_id != record.parent_external_record_id
            or (stored.external_record_group_id or None) != (record.external_record_group_id or None)
        )

    async def _sweep_unreached(
        self, users: list[AppUser], walk: BoxWalk, readers: set[str], *, skip: set[str] = frozenset(),
    ) -> bool:
        """Once a walk has walked every root: the stored records it did not reach, asked about again (every linked
        account's, by stored owner or drive). The sweep only rescues:
        - one that someone it asks sees in Box is written as Box shows it: a share removed or an item moved with no
          event gets its grants from a complete read and its place where it is now;
        - one whose ask failed with an error that is not final is kept by the full sync in progress
          (``note_kept_records``), for that run;
        - any other, which everyone asked answered 403 or 404 about, or which nobody could be asked about, is left
          alone: the platform's unlink after a complete full sync takes it, as it takes anything no run wrote.
        Every read comes before any write (``_apply_sweep``), so a write cannot change who another record's read asks.
        What is stored under roots an earlier run of this walk finished counts as reached (that run cannot be complete,
        so its unlink takes nothing). Returns whether the sweep's own graph reads and writes went through."""
        self._swept_this_run = True
        skipped = await self._stored_under(walk.report.roots_skipped)
        run_complete = self._read_complete
        self._read_complete = True
        # What the walk reached, and each account's records once read (written into another owner's drive, say).
        done = set(walk.reached) | skipped
        sweep = _Sweep(walk.current_owner, placed=set(done))
        asked: dict[str, set[str]] = {}
        await self._sweep_closed_folders(walk, done, sweep)
        done |= sweep.shown
        for user in sorted((u for u in users if u.source_user_id and u.email), key=lambda u: u.source_user_id):
            if self._sign_in_refused:
                continue
            try:
                stored = await self.data_entities_processor.get_records_owned_by(
                    self.connector_id, [user.email], [user.source_user_id],
                )
            except Exception as e:
                error_class.log_skipped_failure(
                    self.logger, "box.sweep.read_failed", e, include_error_text=False, source_user_id=user.source_user_id,
                )
                self._read_complete = False
                continue
            # In this drive, though the walk wrote it as someone else's: an earlier version left the link. A write takes a record
            # out of the drive its node names and no other, so it names this one once more, one that is not stored, then its own.
            strays: dict[str, list[str]] = {}
            for item_id in walk.reached & {r.get("externalRecordId") for r in stored}:
                if (owner := walk.current_owner(item_id)) not in (None, user.source_user_id):
                    strays.setdefault(owner if owner in self._synced_box_user_ids else "", []).append(item_id)
            for own, item_ids in strays.items():
                found = await self.data_entities_processor.get_records_by_external_ids(self.connector_id, sorted(item_ids))
                for drive in (user.source_user_id, NO_DRIVE, own):
                    await self._cut_from_their_place(list(found.values()), drive=drive, inherits=drive == own)
            # ``skip``: accounts this run read in full already (returning ones).
            if user.source_user_id in skip:
                continue
            sweep.placed.update(r["externalRecordId"] for r in stored if r.get("externalRecordId"))
            unreached = await self._sweep_candidates(stored, done, sweep)
            done.update(r["externalRecordId"] for r in stored if r.get("externalRecordId"))
            if unreached:
                asked[user.source_user_id] = {r["externalRecordId"] for r in unreached}
                await self._reread_owned_records(
                    user, readers, stored=unreached, sweep=sweep, owner_reads=user.email.lower() in readers,
                )
        await self._apply_sweep(sweep)
        await self._delete_trashed_after_a_gap(sweep)
        held = sweep.held - sweep.shown
        # A held record is kept whatever its asks did: not counted against the cap or towards the unlink.
        spare = sweep.failed - {u.record.external_record_id for u in sweep.writes} - held
        self._asks_answered |= set(sweep.kinds) - spare - held
        spared: set[str] = set()
        if spare:
            self._unvouched |= spare
            spared = await self._spared_by_count(spare)
            self._keep_records(sorted((await self._record_ids(spared)).values()))
        if held:
            self._unvouched |= held
            self._keep_records(sorted((await self._record_ids(held)).values()))
        self._unanswered = spared | held
        await self._keep_for_refused_accounts(asked, sweep, set(walk.reached) | skipped | sweep.shown | spared | held)
        swept = self._read_complete and not self._sign_in_refused
        self._read_complete = run_complete and swept
        self.logger.info("box.sweep.done", extra={
            "records_read": len(sweep.kinds), "records_shown": len(sweep.shown), "records_kept": len(spare | held),
        })
        return swept

    async def _sweep_closed_folders(self, walk: BoxWalk, done: set[str], sweep: "_Sweep") -> None:
        """What is stored in a folder Box would not list: the walk did not see it, and who sees the folder may open it all the same.
        With an owner the app can act as, it is asked about with the rest of theirs. Otherwise all the walk missed of what that owner
        shares is asked about, once, as it may have gone in there too: each share with such a folder as someone who found it, then
        the owner's others as the last of them. It goes where Box shows it. What nobody shows is left to the unlink."""
        closed = self._refused_listings.keys()
        for owner in sorted({of for of, _ in self._refused_listings.values() if not self._can_read_as(of)}):
            roots = [i for i, entry in walk.entries.items() if entry.get("type") == "folder" and walk.current_owner(i) == owner]
            shares = {root: await self._stored_under([root]) for root in roots}
            seer = None
            for root, inside in sorted(shares.items(), key=lambda share: not share[1] & closed):
                if inside & closed:
                    seer = next((self._linked_users[s] for s in walk.seers.get(root, ()) if self._can_read_as(s)), seer)
                if seer is None:
                    continue
                missed = sorted(inside - done - sweep.kinds.keys())
                stored = await self.data_entities_processor.get_records_by_external_ids(self.connector_id, missed)
                linked = await self._linked(stored.values())
                rows = [{"externalRecordId": i, "mimeType": r.mime_type} for i, r in stored.items() if r.id in linked]
                sweep.placed.update(r["externalRecordId"] for r in rows)
                view = self.data_source.for_user(seer.source_user_id)
                for item_id in [r["externalRecordId"] for r in await self._sweep_candidates(rows, done, sweep)]:
                    update = await self._reread_item(seer, item_id, is_folder=sweep.kinds[item_id], ds=view, sweep=sweep)
                    sweep.writes += [update] if update else []

    async def _keep_for_refused_accounts(self, asked: dict[str, set[str]], sweep: "_Sweep", settled: set[str]) -> None:
        """A platform full sync unlinks what it did not see. Of an account Box would not let the app act as, it saw only
        what others see too, so what that account alone reads is kept from the unlink, for that account alone:

        - its own content (``asked``, by account: what the walk did not reach), and what others share with it (its "Shared
          with Me", with what is under it), unless it is in the drive of an account the app can act as, which settled it;
        - Box showed none of that to anyone who could be asked, so every grant on it goes but those of refused accounts;
        - a record stored in a folder this run did read is no longer in it, so it leaves it, or it would go on inheriting
          that folder's readers. It goes to the top of its drive.

        ``settled``: what the walk or the sweep settled already. A failure leaves the run incomplete, so nothing goes."""
        processor = self.data_entities_processor
        refused = [self._linked_users[b] for b in sorted(self._refused_ids) if b in self._linked_users]
        if not refused or processor.full_sync_running(self.connector_id) is not True:
            return
        own = {i for u in refused for i in asked.get(u.source_user_id, ())} - settled
        kept = set(own)
        readers: dict[str, list[AppUser]] = {}
        try:
            for user in refused:
                shared_group = f"0S:{user.email.lower()}"
                for group_id in (user.source_user_id, shared_group):
                    await processor.note_kept_record_group(self.connector_id, group_id)
                granted = {
                    str(row["externalRecordId"]) for node_id in self._linked_before.get(user.source_user_id, ())
                    for row in await processor.get_user_granted_records(self.connector_id, node_id)
                }
                for external_id in granted:
                    readers.setdefault(external_id, []).append(user)
                shared = await self._unreached_in_scope([
                    row for row in await processor.get_records_owned_by(self.connector_id, [], [shared_group])
                    if row.get("externalRecordId") in granted - settled - sweep.kinds.keys()
                ])
                kept |= await self._stored_under(sorted(r["externalRecordId"] for r in shared))
            records: dict[str, Record] = {}
            for external_id in sorted(kept - settled - (sweep.kinds.keys() - own)):
                record = await processor.get_record_by_external_id(self.connector_id, external_id, raise_on_error=True)
                if record is not None and (external_id in own or not self._can_read_as(record.external_record_group_id)):
                    records[external_id] = record
            narrowed, ungranted = [], []
            for external_id, record in records.items():
                left = bool(record.parent_external_record_id) and record.parent_external_record_id not in records
                if not left and external_id not in readers:
                    ungranted.append(record.id)
                    continue
                stored = await processor.get_file_record_by_id(record.id) or record
                if left:
                    stored.parent_external_record_id, stored.parent_record_type = None, None
                stored.people_unknown = list(_STORED_PEOPLE)
                stored.rewrite_permissions = True
                narrowed.append((stored, [
                    Permission(external_id=u.source_user_id, email=u.email, type=PermissionType.READ, entity_type=EntityType.USER)
                    for u in readers.get(external_id, [])
                ]))
            if not await self._copies_no_source_access():
                for start in range(0, len(narrowed), self.batch_size):
                    await processor.on_new_records(narrowed[start:start + self.batch_size])
                if ungranted:
                    await processor.remove_grants_from_records(ungranted, self.connector_id)
            self._keep_records([record.id for record in records.values()])
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.refused_accounts.keep_failed", e, include_error_text=False)
            self._read_complete = False
            return
        self.logger.info("box.refused_accounts.kept", extra={"accounts": len(refused), "records": len(records)})

    async def _delete_trashed_after_a_gap(self, sweep: "_Sweep") -> None:
        """A gap lost the events since the stored position, a DELETE among them. After the walk that stands in for
        them, a stored record its owner's read answers "trashed" for is deleted, as its DELETE event would have deleted
        it. Every other unreached record stays with the sweep's rule: it only rescues. Box documents a plain 404
        as "not found, or the user does not have access", so only the trash is taken as gone."""
        gone = sorted(sweep.trashed_by_owner - sweep.shown)
        if not gone or not self._walk_after_gap:
            return
        self.logger.info("box.sweep.trashed_deleted", extra={"records": len(gone)})
        await self._execute_deletions(gone)

    async def _spared_by_count(self, failed: set[str]) -> set[str]:
        """Of the records whose sweep ask failed with an error that is not final, those the full sync in progress
        spares. One is spared by at most ``SPARE_RUNS`` consecutive complete platform full syncs (``_settle_asks``
        counts them); at the next its ask's failure no longer spares it, and the unlink takes it, as on base. At most
        ``ASKS_CAP`` records are counted: a first failure past that is not spared (fail closed), and a warning says how
        many. When the counts cannot be read, the run is incomplete, so its unlink takes nothing."""
        if self._asks is None:
            try:
                self._asks = await self._walk_state.read_asks()
            except Exception as e:
                error_class.log_skipped_failure(self.logger, "box.sweep.asks_read_failed", e, include_error_text=False)
                self._read_complete = False
                return set(failed)
        self._asks_failed |= failed
        spared: set[str] = set()
        refused = 0
        for external_id in sorted(failed):
            count = self._asks.failures.get(external_id)
            if count is None:
                if external_id not in self._asks_new and len(self._asks.failures) + len(self._asks_new) >= ASKS_CAP:
                    refused += 1
                    continue
                self._asks_new.add(external_id)
                count = 0
            if count < SPARE_RUNS:
                spared.add(external_id)
        if refused:
            self.logger.warning("box.sweep.asks_full", extra={"records_counted": len(self._asks.failures),
                                                              "records_not_spared": refused, "cap": ASKS_CAP})
        return spared

    async def _settle_asks(self, *, ended: bool) -> None:
        """Once nothing more of the run is read: a record whose ask Box answered this run (shown, or a final
        answer) loses its count, in any run. A complete platform full sync whose own sweep ran then counts one more
        failure for each record whose ask failed in it, and drops every other count: a record not asked in that run (the
        walk reached it, or it is no longer stored or linked) starts again from none. Any other run, a platform full
        sync whose preparation failed and so ran incrementally among them, counts and drops nothing."""
        answered, failed, new = self._asks_answered, self._asks_failed, self._asks_new
        self._asks_answered, self._asks_failed, self._asks_new = set(), set(), set()
        counted = (ended and self._swept_this_run and self.full_sync_coverage().complete
                   and self.data_entities_processor.full_sync_running(self.connector_id) is True)
        if not answered and not failed and not counted:
            return
        if self._asks is None:
            try:
                self._asks = await self._walk_state.read_asks()
            except Exception as e:
                error_class.log_skipped_failure(self.logger, "box.sweep.asks_read_failed", e, include_error_text=False)
                return
        before = dict(self._asks.failures)
        counts = {k: v for k, v in before.items() if k not in answered}
        if counted:
            counts = {k: counts.get(k, 0) + 1 for k in failed if k in counts or k in new}
        self._asks.failures = counts
        if counts != before:
            await self._walk_state.save_asks(self._asks)

    async def _sweep_candidates(self, stored: list[dict], skip: set[str], sweep: "_Sweep") -> list[dict]:
        """Of an account's stored records (``get_records_owned_by`` rows), those a sweep asks about again: every one not
        in ``skip`` and not left out by the sync filters (``_unreached_in_scope``). Every sweep (``_sweep_unreached``,
        ``_sweep_returning``) takes its records from here, and nothing here deletes."""
        chosen = [r for r in stored if r.get("externalRecordId") and r["externalRecordId"] not in skip]
        chosen = await self._unreached_in_scope(chosen)
        for r in chosen:
            sweep.kinds[r["externalRecordId"]] = r.get("mimeType") == MimeTypes.FOLDER.value
        return chosen

    async def _apply_sweep(self, sweep: "_Sweep") -> None:
        """What a sweep's reads found, once all are in: the records Box shows to someone written, parents first, and the
        grants it no longer lists taken. A write that fails leaves the run incomplete: its unlink would take them."""
        try:
            await self._write_rereads(sweep.writes, sweep.ungranted)
        except Exception as e:
            error_class.log_failure(self.logger, "box.sweep.write_failed", e, include_error_text=False)
            self._mark_read_incomplete(e)

    async def _record_ids(self, external_ids: list[str] | set[str]) -> dict[str, str]:
        """External id to record id for those stored; a failed lookup leaves the read incomplete."""
        found: dict[str, str] = {}
        for external_id in sorted(external_ids):
            try:
                record = await self.data_entities_processor.get_record_by_external_id(self.connector_id, external_id)
            except Exception as e:
                error_class.log_skipped_failure(self.logger, "box.sweep.lookup_failed", e, include_error_text=False)
                self._read_complete = False
                continue
            if record is not None:
                found[external_id] = record.id
        return found

    async def _unreached_in_scope(self, stored: list[dict]) -> list[dict]:
        """Of the stored records a walk did not reach, those to read again as their owner. One the filters leave out by
        what is stored is not read: it is noted for the removal helper. Any other is read: the owner's view places one
        they cannot place yet, and one they do not remove yet is kept up to date (``_in_scope``)."""
        if self._scope.is_everything or not stored:
            return stored
        placement = _Placement(self, reads=False, seen=self._seen)
        kept = []
        for row in stored:
            record = await self.data_entities_processor.get_record_by_external_id(self.connector_id, row["externalRecordId"])
            if record is None:
                continue
            check = await placement.check(record, self._scope)
            if check.outcome is not ScopeOutcome.SKIP or not check.removable:
                kept.append(row)
            else:
                self._candidates.add(record.external_record_id)
        return kept

    async def _stored_under(self, root_ids: list[str]) -> set[str]:
        """The stored records under these roots (the roots included). One children read per stored folder."""
        found: set[str] = set(root_ids)
        todo = list(root_ids)
        while todo:
            parent = todo.pop()
            try:
                children = await self.data_entities_processor.get_records_by_parent(self.connector_id, parent)
            except Exception as e:
                error_class.log_skipped_failure(self.logger, "box.sweep.children_read_failed", e, include_error_text=False)
                self._read_complete = False
                continue
            for child in children:
                if child.external_record_id and child.external_record_id not in found:
                    found.add(child.external_record_id)
                    if child.mime_type == MimeTypes.FOLDER.value:
                        todo.append(child.external_record_id)
        return found

    # ---- the folder and owner filters (scope.BoxScope) ----------------------------------------------------------

    @classmethod
    def sync_filter_problems(cls, sync_values: dict) -> list[str]:
        return value_problems(sync_values)

    async def _load_scope(self) -> None:
        """This run's filters, read strictly: a store that cannot answer, or a folder or owner value that is neither an
        ID nor a link (or a folder filter In), stops the run (``FilterSettingsUnavailableError``) instead of syncing
        what they leave out. Under an owner filter, what runs learned under it is read too (``OwnerScopeState``)."""
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, "box", self.connector_id, self.logger, strict=True,
        )
        self._cached_date_filters = self._get_date_filters()
        scope = BoxScope.from_filters(self.sync_filters)
        self._owner_state = OwnerScopeState(scope.owners.key())
        self._owner_logins = {}
        if not scope.owners.is_everything:
            self._owner_state = await self._walk_state.read_owner_scope(scope.owners.key())
            self._owner_logins = dict(self._owner_state.logins)
            if not scope.owners.exclude and scope.owners.missing:
                scope = scope.found_owner_keys(self._owner_state.found)
        self._scope = await self._locate_chosen_folders(scope)

    async def _locate_chosen_folders(self, scope: BoxScope) -> BoxScope:
        """Under the folder filter's In: each chosen folder where its owner keeps it, so the folders above it are kept
        (PASS_THROUGH). A chosen folder is read as its owner: the owner of its stored record, or, for one not stored
        (its owner left out by the owner filter, say), the owner an earlier run learned or a picker kept as an owner
        hint (``_chosen_folder_place``), else the owner the folder browser offered it from. One not stored whose owner
        has no active PipesHub account is held for them, however that owner was learned (``_held_for_owner``). One not
        found this run holds the filter: the walk reads through what it would leave out. Its applied mark is forgotten
        first, so the whole pass runs once it is found and takes what was written meanwhile."""
        self._chosen_folder_owners, self._chosen_left_out, self._chosen_owner_hints = {}, set(), {}
        self._chosen_owner_hints_read = {}
        self._chosen_owner_logins = {}
        self._chosen_pending_owners, self._chosen_pending_unknown, self._browsed_owners = {}, False, None
        self._chosen_trashed, self._chosen_refused = set(), {}
        folders = scope.folders
        await self._forget_unfound_of_another_filter(scope.key())
        if folders.exclude or folders.is_everything:
            return scope
        self._chosen_owner_hints = await self._read_chosen_owner_hints(folders.folder_ids)
        self._chosen_owner_hints_read = dict(self._chosen_owner_hints)
        found: dict[str, Ancestry | None] = {}
        for folder_id in sorted(folders.folder_ids):
            place = await self._chosen_folder_place(folder_id, scope)
            waits = folder_id in self._chosen_pending_owners
            if place is None and not waits and (browsed := await self._browsed_owner(folder_id)):
                place = await self._chosen_folder_place(folder_id, scope, also=[browsed])
            found[folder_id] = place
        scope = scope.locate_folders(found)
        await self._save_chosen_owner_hints(folders.folder_ids)
        if scope.folders.missing:
            await forget_applied_scope(self.config_service, self.connector_id, filter_key=FOLDER_FILTER)
        return scope

    async def _apply_found_after_walk(self) -> BoxScope:
        """After a full walk that held the folder filter: the chosen folders looked for again. The rest of the run (its
        whole pass among it) is under the located scope, as the next run begins under it, and the folders above the
        chosen ones found now are written first, as the walk did not write them: access granted on them reaches the
        chosen folder only through them. When every one is found, the whole pass removes what is left: the held walk
        wrote nothing new outside the chosen folders and kept what is stored up to date. While one is still missing,
        the filter stays held this run. The scope to tell the admin about: the folders still not found."""
        if not self._scope.folders.missing:
            return self._scope
        located = await self._located_after_walk()
        self._scope = located
        await self._write_folders_above_chosen()
        return located

    async def _located_after_walk(self) -> BoxScope:
        """The run's scope with the chosen folders not found when it began looked for again, once its walk has read Box:
        a folder the walk wrote is stored now, and one it met at a user's root has a known owner. While the owner filter
        leaves owners out, a folder still not found is read as each of them: its owner's content is never walked. It is
        also read as the Box users with no active PipesHub account (``_unwalked_box_users``), a few at once, until one
        sees it and Box names its owner (``_owner_named_to``): no walk reads them either, and a folder picked from their
        listing in the folder browser leaves no owner hint. The owner that look finds is kept (``remember_browsed_owners``),
        so later runs read the folder as them alone. A folder still not stored, read as an owner with no active PipesHub
        account, is not found, and the filter stays held, whether that owner came from an owner hint (a typed ID or path
        leaves one), the folder browser or this look (``_held_for_owner``). A folder that look found as none of them,
        each answering Box's plain 404, is not looked for that way again for a day, or until the folder or owner filter
        or those users change (``_read_unfound``)."""
        scope = self._scope
        if not scope.folders.missing:
            return scope
        found: dict[str, Ancestry | None] = {
            folder_id: Ancestry(folder_id, parents, True) for folder_id, parents in scope.folders.located
        }
        left_out = [str(u.get('id')) for u in self._listed_users
                    if u.get('id') and scope.owner_check(u) is ScopeOutcome.SKIP] if not scope.owners.missing else []
        unwalked = ([u for u in await self._unwalked_box_users() if u not in left_out]
                    if self.data_source is not None else [])
        key = scope.key()  # both filters: the owner filter decides whom a look reads a folder as (``left_out``)
        kept = await self._read_unfound(key, unwalked) if unwalked else frozenset()
        unfound: set[str] = set()
        named: dict[str, str] = {}
        for folder_id in sorted(scope.folders.missing):
            place = await self._chosen_folder_place(folder_id, scope, also=left_out)
            waits = folder_id in self._chosen_pending_owners  # held for its owner now, or when the run began
            if place is None and not waits and (browsed := await self._browsed_owner(folder_id)):
                place = await self._chosen_folder_place(folder_id, scope, also=[browsed])
                waits = folder_id in self._chosen_pending_owners
            if place is None and unwalked and not waits:
                if folder_id in (kept or ()):
                    unfound.add(folder_id)
                else:
                    owner, settled = await self._owner_named_to(folder_id, unwalked)
                    if owner:
                        named[folder_id] = owner
                        place = await self._chosen_folder_place(folder_id, scope, also=[owner])
                    elif settled:
                        unfound.add(folder_id)
            found[folder_id] = place
            if place is not None:  # found since the run began (a walk met it): it no longer waits for its owner
                self._chosen_pending_owners.pop(folder_id, None)
        if unwalked and unfound != kept:
            await self._save_unfound(key, unwalked, unfound)
        await self.remember_browsed_owners(named)
        located = scope.locate_folders(found)
        await self._save_chosen_owner_hints(scope.folders.folder_ids)
        return located

    def _note_chosen_met(self, entry: dict) -> None:
        """A chosen folder not found met by the walk (at a user's root): its owner, to read it as next."""
        item_id = str(entry.get('id') or '')
        owner = str((entry.get('owned_by') or {}).get('id') or '')
        if owner and entry.get('type') == 'folder' and item_id in self._scope.folders.missing:
            self._chosen_owner_hints.setdefault(item_id, owner)

    def _chosen_owners_path(self) -> str:
        return f"/services/connectors/{self.connector_id}/box/folder_filter_owners"

    async def _read_owner_hints(self) -> dict[str, str] | None:
        """Every owner hint kept, by folder ID; None when they cannot be read."""
        try:
            state = await self.config_service.get_config(
                self._chosen_owners_path(), use_cache=False, keep_in_cache=False, raise_on_error=True,
            )
        except Exception as e:  # only a hint: a folder not stored is then not found this run, and the filter holds
            error_class.log_skipped_failure(self.logger, "box.scope.chosen_owners_unread", e, include_error_text=False)
            return None
        owners = state.get("owners") if isinstance(state, dict) else None
        return {str(k): str(v) for k, v in owners.items() if v} if isinstance(owners, dict) else {}

    async def _read_chosen_owner_hints(self, folder_ids: Iterable[str]) -> dict[str, str]:
        wanted = set(folder_ids)
        return {k: v for k, v in (await self._read_owner_hints() or {}).items() if k in wanted}

    async def _change_owner_hints(self, change: Callable[[dict[str, str]], dict[str, str]]) -> None:
        """``change`` applied to the hints as stored, not to an earlier read: a hint a picker or a run in another process
        saved meanwhile stays. Best effort."""

        def apply(current: object) -> object:
            owners = current.get("owners") if isinstance(current, dict) else None
            stored = {str(k): str(v) for k, v in owners.items() if v} if isinstance(owners, dict) else {}
            changed = change(dict(stored))
            if changed == stored:
                return NO_CHANGE
            # The most recent last: hints for folders no filter names yet (a picker's) are kept up to a bound.
            return {"owners": dict(list(changed.items())[-_MAX_OWNER_HINTS:])}

        try:
            await self.config_service.update_config(self._chosen_owners_path(), apply, keep_in_cache=False)
        except Exception as e:
            error_class.log_failure(self.logger, "box.scope.chosen_owners_unsaved", e, include_error_text=False)

    async def _save_chosen_owner_hints(self, folder_ids: Iterable[str]) -> None:
        """Keep the owner of each chosen folder found, and of each one the walk met, for the runs after this one. Only
        what this run learned is written over what is stored: a hint a picker saved meanwhile, or one this run could
        not check, stays."""
        wanted = set(folder_ids)
        read = self._chosen_owner_hints_read
        learned = {k: v for k, v in self._chosen_owner_hints.items() if k in wanted and read.get(k) != v}
        learned.update({k: v for k, v in self._chosen_folder_owners.items() if k in wanted})
        if not learned:
            return
        def keep_newer(stored: dict[str, str]) -> dict[str, str]:
            # Only over a hint as this run read it: one a picker saved since is newer than what the run learned.
            return {**stored, **{k: v for k, v in learned.items() if stored.get(k) == read.get(k)}}

        async with self._owner_hints_lock:
            await self._change_owner_hints(keep_newer)

    async def remember_picked_owner(self, folder_id: str, owner_id: str) -> None:
        """The owner a picker read a folder as, where it found the folder by that owner's path: a run reads a chosen
        folder not stored as that owner too, as the walk may never meet it (an owner not synced as a user). Only a
        hint: the run still reads the folder as them and checks they own it, and while they have no active PipesHub
        account the folder waits for them and holds the filter, as any folder not stored does (``_held_for_owner``).
        Best effort."""
        def picked(stored: dict[str, str]) -> dict[str, str]:
            stored.pop(folder_id, None)
            return {**stored, folder_id: owner_id}

        async with self._owner_hints_lock:
            await self._change_owner_hints(picked)

    async def _read_browsed_owners(self) -> dict[str, str]:
        """Every browsed owner kept, by folder ID, the most recent last. A failed read raises."""
        saved = await self.box_cursor_sync_point.read_sync_point(self.BROWSED_OWNERS_KEY)
        owners = (saved or {}).get("owners") or {}
        if isinstance(owners, str):
            owners = json.loads(owners or "{}")
        return {str(k): str(v) for k, v in owners.items() if k and v} if isinstance(owners, dict) else {}

    async def _browsed_owner(self, folder_id: str) -> str | None:
        """The browsed owner kept for this folder, read once a run; None when there is none or they cannot be read."""
        if self._browsed_owners is None:
            try:
                self._browsed_owners = await self._read_browsed_owners()
            except Exception as e:  # only a shortcut: the look among the users no walk reads still finds the folder
                error_class.log_skipped_failure(self.logger, "box.scope.browsed_owners_unread", e, include_error_text=False)
                self._browsed_owners = {}
        return self._browsed_owners.get(folder_id)

    async def remember_browsed_owners(self, owners: Mapping[str, str]) -> None:
        """Keep the owner of each of these folders, as the folder browser offered it (from the user who owns it) or a
        look among the users no walk reads found it: a run reads a chosen folder not stored as that owner alone, instead
        of asking every such user. Kept across full syncs, the most recent last, up to a bound. Best effort."""
        if not owners:
            return
        async with self._browsed_owners_lock:
            try:
                stored = await self._read_browsed_owners()
                # Already kept, and the most recent: a folder offered again is moved last, the least recently offered
                # being the first the bound drops.
                if list(stored.items())[-len(owners):] == list(owners.items()):
                    return
                merged = {k: v for k, v in stored.items() if k not in owners}
                merged.update(owners)
                kept = dict(list(merged.items())[-_MAX_BROWSED_OWNERS:])
                # As JSON text: a sync point is stored as flat properties, and Neo4j refuses a map as a property value.
                await self.box_cursor_sync_point.update_sync_point(
                    self.BROWSED_OWNERS_KEY, {"keepOnFullSync": True, "owners": json.dumps(kept)},
                )
            except Exception as e:  # the look among the users no walk reads still finds the folder
                error_class.log_failure(self.logger, "box.scope.browsed_owners_unsaved", e, include_error_text=False)
                return
            if self._browsed_owners is not None:
                self._browsed_owners.update(owners)

    async def _active_logins(self) -> set[str] | None:
        """The active PipesHub users' emails; None when they cannot be read, or are read as none."""
        try:
            return await self._pipeshub_emails() or None
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.scope.active_users_unread", e, include_error_text=False)
            return None

    async def _held_for_owner(self, folder_id: str, owner: str, login: str) -> bool:
        """Whether a chosen folder with no live stored record, read as its owner (``owner``, ``login``), waits for them:
        it does while they have no active PipesHub account, however that owner was learned (an owner hint a typed ID or
        path left, the folder browser, a look among the users no walk reads). No full sync walks them, so no walk writes
        the folder, and found, the filter would remove everything outside a folder nothing is written in. So it is not
        found and the folder filter holds: it removes nothing until the owner signs in to PipesHub and a walk writes the
        folder. It is kept as waiting for them (``_chosen_pending_owners``) and told so, never as not found, and its
        owner hint stays as it was. One read while the active PipesHub users cannot be read is held too, and nothing is
        told of it. Never waiting for the app's service account, which never signs in (the folder browser keeps no owner
        that is it either): its folder is held as not found until a walk writes it."""
        active = await self._active_logins()
        if active is not None and login in active:
            return False
        service = await self.data_source.service_account_id()
        if owner != service:
            self._chosen_pending_owners[folder_id] = login or owner
            # While Box does not say who the service account is, any owner may be it: nothing is told either way.
            self._chosen_pending_unknown = self._chosen_pending_unknown or active is None or service is None
        return True

    def _trashed_chosen(self, folder_id: str) -> None:
        """A chosen folder a read found in the trash: not found, a settled answer, so it no longer waits for its owner
        this run either (held when the run began, before its owner trashed it)."""
        self._chosen_trashed.add(folder_id)
        self._chosen_pending_owners.pop(folder_id, None)

    async def _chosen_folder_place(self, folder_id: str, scope: BoxScope, also: Sequence[str] = ()) -> Ancestry | None:
        """A chosen folder's place, read as its owner: first the owner of its stored record, then the owner learned
        for it, then ``also``. A read by someone else that names another owner is made again as that owner, whose
        path holds every folder above it. None: not found (no such owner read it, or it is in the trash), or, with no
        live stored record, read as an owner with no active PipesHub account (``_held_for_owner``). A folder whose owner
        the owner filter leaves out is found (``_chosen_left_out``): both filters narrow, so it adds nothing, and the
        folder filter still applies to the rest."""
        record = await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, folder_id, raise_on_error=True,
        )
        if self.data_source is None or (record is not None and record.mime_type != MimeTypes.FOLDER.value):
            return None
        # A record in the trash (an earlier filter removed it, say) is not stored content: no walk keeps it up to date.
        stored = record is not None and not record.is_deleted
        queue = [record.external_record_group_id if record is not None else None,
                 self._chosen_owner_hints.get(folder_id), *also]
        tried: set[str] = set()
        while queue:
            owner = queue.pop(0)
            if stored and owner in self._refused_ids:
                self._chosen_refused[folder_id] = owner
            if not owner or owner in tried or not self._may_act_as(owner):
                continue
            tried.add(owner)
            response = await self.data_source.for_user(owner).folders_get_folder_by_id(folder_id, fields=ITEM_FIELDS)
            if not response.success:
                if self._refused_as_user(response):
                    # Not asked again about this folder, nor about each of their others.
                    self._refused_ids, queue = self._refused_ids | {owner}, [owner, *queue]
                self.logger.debug("box.scope.chosen_folder_unread", extra={"item_id": folder_id})
                if response.status == 404 and response.code == 'trashed':
                    self._trashed_chosen(folder_id)
                continue
            entry = self._to_dict(response.data)
            if entry.get('item_status') == 'trashed':
                self._trashed_chosen(folder_id)
                return None
            actual = str((entry.get('owned_by') or {}).get('id') or '')
            if actual != owner:
                queue.insert(0, actual)
                continue
            kept = scope.owner_check(entry.get('owned_by')) is not ScopeOutcome.SKIP
            login = str((entry.get('owned_by') or {}).get('login') or '').strip().lower()
            if kept and not stored and await self._held_for_owner(folder_id, owner, login):
                return None
            self._chosen_owner_hints[folder_id] = owner
            if kept:
                self._chosen_folder_owners[folder_id] = owner
                if login:
                    self._chosen_owner_logins[folder_id] = login
            elif not scope.owners.missing:
                # While the owner filter is held it removes nothing, so the admin hears of it only once it applies.
                self._chosen_left_out.add(folder_id)
            return owner_view_place(entry)
        return None

    async def _unwalked_box_users(self) -> list[str]:
        """The Box users this run lists that a full sync does not walk (it walks only active PipesHub users) and the app
        may act as. A chosen folder of theirs is met by no walk and, picked from the folder browser, has no owner hint,
        so it is found only by reading it as them. Empty when the active PipesHub users cannot be read, or are read as
        none (as ``_pending_owner_folders`` takes it: as no user, every Box user would be one no walk reads): the folder
        is then not found, as before."""
        try:
            active = await self._pipeshub_emails()
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.scope.active_users_unread", e, include_error_text=False)
            return []
        if not active:
            return []
        return [
            box_id for entry in self._listed_users
            if (box_id := str(entry.get('id') or '')) and self._may_act_as(box_id)
            and str(entry.get('login') or '').strip().lower() not in active
        ]

    async def _owner_named_to(self, folder_id: str, readers: Sequence[str]) -> tuple[str | None, bool]:
        """The owner Box names to the first of ``readers`` who sees this folder, read ``_READS_AT_ONCE`` at a time as
        the folder picker reads Box, so no batch is read after the one that sees it. With no owner: whether every reader
        got Box's plain 404, a settled answer. A trashed folder (404 "trashed") may be restored, and an error, 429 or
        5xx may pass, so none of them settles it."""
        settled = True
        for start in range(0, len(readers), _READS_AT_ONCE):
            batch = readers[start:start + _READS_AT_ONCE]
            answers = await asyncio.gather(*(
                self.data_source.for_user(r).folders_get_folder_by_id(folder_id, fields=ITEM_FIELDS) for r in batch
            ))
            for response in answers:
                if response.success:
                    if owner := str((self._to_dict(response.data).get('owned_by') or {}).get('id') or ''):
                        return owner, False
                    settled = False
                elif response.status == 404:
                    settled = settled and response.code != 'trashed'
                else:
                    settled = False
                    self.logger.warning("box.scope.owner_probe_unread", extra={
                        "operation": "folders_get_folder_by_id", "item_id": folder_id, "status": response.status,
                        "code": response.code,
                        "reason": redact_error_for_log(response.message or response.error or "", max_len=200),
                    })
        return None, settled

    def _unfound_path(self) -> str:
        return f"/services/connectors/{self.connector_id}/box/folder_filter_unfound"

    @staticmethod
    def _readers_mark(readers: Iterable[str]) -> str:
        """The users a look read a folder as, short however many there are."""
        return hashlib.sha256(",".join(sorted(readers)).encode()).hexdigest()

    async def _forget_unfound_of_another_filter(self, key: str) -> None:
        """Forget the chosen folders a look found as no one once the filters they were kept for (``BoxScope.key``) are
        not the ones applied, so a filter changed and changed back looks for them again."""
        try:
            state = await self.config_service.get_config(
                self._unfound_path(), use_cache=False, keep_in_cache=False, raise_on_error=True,
            )
            if isinstance(state, dict) and state and state.get("filter") != key:
                await self.config_service.update_config(self._unfound_path(), lambda _current: {}, keep_in_cache=False)
        except Exception as e:  # ``_read_unfound`` still keeps them only for the filter they were kept for
            error_class.log_failure(self.logger, "box.scope.unfound_unforgotten", e, include_error_text=False)

    async def _read_unfound(self, key: str, readers: Iterable[str]) -> frozenset[str] | None:
        """The chosen folders a finished look among the users no walk reads (``readers``) found as none of them, under
        the filters ``key`` (``BoxScope.key``); None when they were kept for other filters or other users (a user added
        since was never asked) or more than a day ago (one asked may have been given the folder since), empty when none
        are kept or they cannot be read."""
        try:
            state = await self.config_service.get_config(
                self._unfound_path(), use_cache=False, keep_in_cache=False, raise_on_error=True,
            )
        except Exception as e:  # each folder is then looked for again this run
            error_class.log_skipped_failure(self.logger, "box.scope.unfound_unread", e, include_error_text=False)
            return frozenset()
        if not isinstance(state, dict) or not state:
            return frozenset()
        if state.get("filter") != key or state.get("readers") != self._readers_mark(readers):
            return None
        at = state.get("at")
        if not isinstance(at, int) or get_epoch_timestamp_in_ms() - at > UNFOUND_RECHECK_MS:
            return None
        return frozenset(str(f) for f in state.get("ids") or [])

    async def _save_unfound(self, key: str, readers: Iterable[str], folder_ids: set[str]) -> None:
        try:
            kept = {
                "filter": key, "readers": self._readers_mark(readers), "at": get_epoch_timestamp_in_ms(),
                "ids": sorted(folder_ids)[:_MAX_OWNER_HINTS],
            }
            await self.config_service.update_config(self._unfound_path(), lambda _current: kept, keep_in_cache=False)
        except Exception as e:  # looked for again next full sync
            error_class.log_failure(self.logger, "box.scope.unfound_unsaved", e, include_error_text=False)

    async def _pending_owner_folders(self, scope: BoxScope) -> dict[str, str] | None:
        """The chosen folders whose owner has no active PipesHub account yet, folder ID to the owner's login: no run
        walks their owner, so they sync once that owner signs in to PipesHub. Those found (stored by a walk, an earlier
        run's or this one's) hold nothing; those this run held for their owner (``_held_for_owner``,
        ``_chosen_pending_owners``), whatever named that owner, hold the folder filter.
        None when the active PipesHub users cannot be read, or none are read yet, so that nothing is told either way."""
        folders = scope.folders
        if folders.exclude or folders.is_everything:
            return {}
        held = {f: login for f, login in self._chosen_pending_owners.items() if f in folders.missing}
        found = {f: login for f, login in self._chosen_owner_logins.items()
                 if f in folders.folder_ids and f not in folders.missing}
        if self._chosen_pending_unknown and held:
            return None
        if not found:
            return dict(sorted(held.items()))
        active = await self._active_logins()
        if active is None:
            return None
        return dict(sorted({**{f: login for f, login in found.items() if login not in active}, **held}.items()))

    def _not_found_folders(self, scope: BoxScope) -> list[str]:
        """The chosen folders not found, but for those held only while their owner signs in to PipesHub."""
        return sorted(set(scope.folders.missing) - set(self._chosen_pending_owners))

    async def _write_folders_above_chosen(self) -> None:
        """The folders above each chosen folder found, written where they are not stored: access granted on them reaches
        the chosen folder only through them. A chosen folder moved, or found only after a run that held the filter,
        has such folders that no walk or event of this run would write. Each is read as the chosen folder's owner."""
        for folder_id, owner in sorted(self._chosen_folder_owners.items()):
            above = dict(self._scope.folders.located).get(folder_id)
            if above and self._may_act_as(owner):
                await self._ensure_parent_folders_exist(owner, list(above), ds=self.data_source.for_user(owner))

    def _find_chosen_owners(self) -> None:
        """Owners chosen under In are found in a complete user list (by ID or login); others in what a walk meets."""
        if self._user_list_complete:
            self._note_owners(self._listed_users)
            self._scope = self._scope.locate_owners(self._listed_users)

    async def _save_owner_state(self) -> None:
        """Keep what this run learned under the owner filter: the owners its In found, and the logins of the Box IDs it
        names. Written only when that changed."""
        owners = self._scope.owners
        if owners.is_everything:
            return
        ids = {k.removeprefix("id:") for k in owners.folder_ids if k.startswith("id:")}
        logins = {i: v for i, v in {**self._owner_state.logins, **self._owner_logins}.items() if i in ids}
        found = frozenset() if owners.exclude else frozenset(self._scope.found_owners)
        state = replace(self._owner_state, found=found, logins=logins)
        if state != self._owner_state and await self._walk_state.save_owner_scope(state):
            self._owner_state = state

    async def _stored_above(self, external_id: str) -> tuple[tuple[str, ...] | None, bool]:
        """The stored folders above a record, nearest first, and whether they reach the top; (None, False) when it is
        not stored. What this run read afresh is not used: this is the place a record keeps."""
        record = await self.data_entities_processor.get_record_by_external_id(self.connector_id, external_id)
        if record is None:
            return None, False
        above: list[str] = []
        parent_id = record.parent_external_record_id
        while parent_id and parent_id not in above and len(above) < _MAX_DEPTH:
            above.append(parent_id)
            parent = await self.data_entities_processor.get_record_by_external_id(self.connector_id, parent_id)
            if parent is None:
                return tuple(above), False
            parent_id = parent.parent_external_record_id
        return tuple(above), not parent_id

    async def _remove_out_of_scope(self, *, full_pass: bool, hold_on_failure: bool = False) -> None:
        """Remove the stored records the filters leave out, through the mixin's two removal calls alone
        (``FolderIdScoped``), so none skips its rules or its coverage rule: ``full_pass`` a whole pass once per change of
        each filter (``remove_records_outside_folder_scope``), and always the records this run met out of scope, each
        with what is stored under it (``_remove_met_out_of_scope``). Contents go before their folder. Nothing goes for
        the owner filter while it is held. With no filter set, nothing is read.

        A removal that is not complete (a delete or read failed, a folder kept back since something is still stored in
        it, a record that cannot be placed) is made again. The whole pass runs until one completes. For what a run met
        out of scope, ``hold_on_failure`` (an event batch): the stream position does not move, so Box reports those
        changes again and what is left goes then. A full sync never counts it as a gap, so the platform's unlink of what
        it did not see, which takes away access Box removed, still runs."""
        scope = self._scope
        if scope.is_everything:
            self._candidates.clear()
            return
        candidates, self._candidates = self._candidates, set()
        results: list[ScopeRemoval] = []
        # The filters whose whole pass did not run now: what this run met out of scope is theirs to remove.
        met_by: list[tuple[str, FolderIdScope]] = []
        for filter_key, part in ((FOLDER_FILTER, scope.folders), (OWNER_FILTER, scope.owners)):
            if part.is_everything:
                continue
            result = None
            if full_pass:
                async with self._removing(filter_key):
                    used = self._folder_scope_used
                    result = await self.remove_records_outside_folder_scope(part)
                    if part.missing:
                        # Held: the pass removed nothing, and the mixin's coverage rule (nothing outside the values
                        # found was written) does not hold for Box, whose walk reads through a held owner filter.
                        self._folder_scope_used = used
            if result is not None:
                results.append(result)
            else:
                met_by.append((filter_key, part))
        if candidates and met_by and self._read_complete:
            results += await self._remove_met_out_of_scope(candidates, met_by)
        elif candidates and met_by:
            # Part of this run's changes may be unwritten, a move out of these folders among them: what was met waits.
            # A walk meets it again; the event path owes each a read (``_owe_scope_reads``), so none is dropped.
            self.logger.info("box.scope.removal_waits", extra={"records": len(candidates)})
            self._candidates |= candidates
        await self._report_scope(results, hold_on_failure=hold_on_failure)

    async def _remove_met_on_the_event_path(self, reconciler: EventReconciler) -> bool:
        """After marks were applied: remove what the event path met out of scope, as the event path does. The stream position is not
        held; what cannot go now is owed a read instead, as a mark kept in KV with the others, and goes when that read
        meets it out of scope again. A record waits while a change under it (or to it) is still pending, as a move
        back into scope may be among them and the removal takes what is stored under it; and all wait while this run's
        reads are not complete. A removal that is not complete is owed again. False when the marks cannot be stored:
        the page is not passed then."""
        if self._scope.is_everything or not self._candidates:
            self._candidates.clear()
            return True
        waiting = await self._candidates_that_wait(reconciler)
        self._candidates -= waiting
        if self._candidates:
            tried = set(self._candidates)
            was_complete = self._read_complete
            await self._remove_out_of_scope(full_pass=False, hold_on_failure=True)
            if was_complete and not self._read_complete:
                # Not complete: each is read again next run, and what is left goes then.
                self._read_complete = was_complete
                waiting |= tried
            waiting |= self._candidates
            self._candidates.clear()
        if not waiting:
            return True
        self.logger.info("box.scope.removal_owed", extra={"records": len(waiting)})
        await self._owe_scope_reads(reconciler, waiting)
        if await reconciler.save():
            return True
        self._changes_not_kept()
        return False

    async def _candidates_that_wait(self, reconciler: EventReconciler) -> set[str]:
        if not self._read_complete:
            return set(self._candidates)
        pending = {m.id for m in reconciler.marks.values() if m.kind == 'item'}
        if not pending:
            return set()
        waiting: set[str] = set()
        for external_id in self._candidates:
            if external_id in pending or await self._stored_below_any(external_id, pending):
                waiting.add(external_id)
        return waiting

    async def _stored_below_any(self, folder_id: str, wanted: set[str]) -> bool:
        """Whether any of ``wanted`` is stored under this record, at any depth."""
        frontier, visited = [folder_id], {folder_id}
        for _ in range(_MAX_DEPTH):
            below: list[str] = []
            for parent_id in frontier:
                for child in await self.data_entities_processor.get_records_by_parent(
                    connector_id=self.connector_id, parent_external_record_id=parent_id,
                ) or []:
                    child_id = child.external_record_id
                    if not child_id or child_id in visited:
                        continue
                    if child_id in wanted:
                        return True
                    visited.add(child_id)
                    below.append(child_id)
            if not below:
                return False
            frontier = below
        return False

    async def _owe_scope_reads(self, reconciler: EventReconciler, external_ids: set[str]) -> None:
        """Each record is read again as its owner on the next run (a mark, retried until it settles): a read that finds
        it out of scope makes it a candidate again, and one that finds it back in scope writes it."""
        for external_id in sorted(external_ids):
            stored = await self.data_entities_processor.get_record_by_external_id(self.connector_id, external_id)
            if stored is None:
                continue
            owned_by = self._seen.get(external_id, (None, None))[1] or {}
            owner = str(owned_by.get('id') or '') or stored.external_record_group_id or None
            item_type = 'folder' if stored.mime_type == MimeTypes.FOLDER.value else 'file'
            reconciler._add(Mark('item', external_id, item_type, owner, narrowing=True))

    async def _remove_met_out_of_scope(
        self, candidates: set[str], filters: list[tuple[str, FolderIdScope]],
    ) -> list[ScopeRemoval]:
        """The one place the stored records a run met out of scope are removed, each with what is stored under it: a file
        or folder moved into an excluded folder after its filter was applied, say, which no whole pass meets again. The
        mixin's ``remove_records_found_outside``, each record with its place as this run found it (``folder_ancestry``),
        so its rules hold: what is under a record is placed below it, contents go before what holds them. Each filter
        gets only what it leaves out, and a held one (which removes nothing) none, so neither reports the other's
        records as not placed."""
        records = []
        for external_id in sorted(candidates):
            record = await self.data_entities_processor.get_record_by_external_id(self.connector_id, external_id)
            if record is not None:
                records.append(record)
        results = []
        for filter_key, part in filters:
            if part.missing:
                continue
            async with self._removing(filter_key):
                placed = await self.folder_ancestry(records)
                found = [(record, place) for record in records if (place := placed.get(record.id)) is not None
                         and part.outcome(place) in (ScopeOutcome.SKIP, ScopeOutcome.PASS_THROUGH)]
                if found:
                    results.append(await self.remove_records_found_outside(part, found))
        return results

    @asynccontextmanager
    async def _removing(self, filter_key: str) -> AsyncGenerator[None, None]:
        """One removal through the mixin's calls, for one of Box's two filters: ``folder_ancestry`` places records by
        that filter's rule (the owner filter's only "folder" above an item is its owner), the applied mark is kept under
        its key, and one placement serves the whole removal, so its lookups are made once."""
        self._removal_placement = _Placement(self, reads=True, seen=self._seen)
        self._removing_owners = filter_key == OWNER_FILTER
        self.folder_scope_filter = filter_key
        try:
            yield
        finally:
            self._removal_placement = None
            self._removing_owners = False
            vars(self).pop("folder_scope_filter", None)

    async def _remove_filtered_files(self) -> None:
        """Remove the stored files this run met that the file type or date filter leaves out now: the filter was
        changed after they were synced, or they were changed after it (a rename to another type, say). Each is deleted as
        Box's own deletes are, so writing it again (the filter cleared) brings it back. Folders are never removed by
        these filters. A delete that fails is met again by the next run that reads the file."""
        filtered, self._filtered_files = self._filtered_files, set()
        removed = 0
        for external_id in sorted(filtered):
            try:
                record = await self.data_entities_processor.get_record_by_external_id(self.connector_id, external_id)
                if record is None or record.mime_type == MimeTypes.FOLDER.value:
                    continue
                await self.data_entities_processor.on_record_deleted(record_id=record.id)
                removed += 1
            except Exception as e:
                error_class.log_skipped_failure(
                    self.logger, "box.file_filter.removal_failed", e, include_error_text=False, item_id=external_id,
                )
        if removed:
            self.logger.info("box.file_filter.removed", extra={"records_removed": removed})
            await self.notify(
                type=NotificationType.CONNECTOR_INFO,
                severity=NotificationSeverity.INFO,
                title=f"{self.connector_instance_name or 'Box'}: removed content the filters leave out",
                message=(f"{removed} file(s) synced before are outside the connector's file type or date filter now, "
                         "and were removed from PipesHub."),
            )

    async def _report_scope(self, results: list[ScopeRemoval], *, hold_on_failure: bool) -> None:
        """Tell the admin how many records the filters removed. In an event batch, a removal that is not complete keeps
        the stream position, so the changes it was for are reported again."""
        removed = sum(r.removed for r in results)
        if hold_on_failure and any(not r.complete for r in results):
            self._read_complete = False
        if removed:
            self.logger.info("box.scope.removed", extra={"records_removed": removed})
            await self.notify(
                type=NotificationType.CONNECTOR_INFO,
                severity=NotificationSeverity.INFO,
                title=f"{self.connector_instance_name or 'Box'}: removed content the filters leave out",
                message=(f"{removed} item(s) synced before are outside the connector's folder or owner filter now, and "
                         "were removed from PipesHub."),
            )

    def _entries(self, filter_key: str, wanted: Iterable[str]) -> str:
        """A filter's entries among ``wanted``, by position in the saved filter (an owner value may be an email)."""
        chosen = self.sync_filters.get(filter_key) if self.sync_filters else None
        values = chosen.as_list() if chosen is not None else []
        parse = box_folder_id if filter_key == FOLDER_FILTER else owner_key
        wanted = set(wanted)
        positions = [str(n) for n, value in enumerate(values, start=1) if parse(value) in wanted]
        return ("entry " if len(positions) == 1 else "entries ") + ", ".join(positions)

    def _held_message(self, scope: BoxScope, not_found: Sequence[str] | None = None) -> str:
        """``not_found``: the chosen folders to tell as not found; ``_not_found_folders`` by default."""
        parts = []
        if scope.owners.missing:
            parts.append(
                f"Owners: {self._entries(OWNER_FILTER, scope.owners.missing)} of the owner filter match no Box user and "
                "no owner of the content synced. Until every owner it names is found, the owner filter removes nothing, "
                "content outside the owners found is not newly synced but what was synced before is kept up to date, "
                "and some access removed in Box may still show in PipesHub. Check the user IDs and logins in the owner "
                "filter."
            )
        if not_found := self._not_found_folders(scope) if not_found is None else not_found:
            parts.append(
                f"Folders: {self._entries(FOLDER_FILTER, not_found)} of the folder filter were not found. "
                "A folder is found once the app can read it as its owner in Box. Until every folder it names is found, "
                "the folder filter removes nothing, content outside the folders found is not newly synced but what was "
                "synced before is kept up to date. Check the folder IDs and links in the folder filter."
            )
        return " ".join(parts)

    def _pending_owner_message(self, pending: dict[str, str]) -> str:
        """A soft, self-healing note for chosen folders whose owner has not signed in to PipesHub yet. Where one holds
        the folder filter (``_chosen_pending_owners``), it says what the filter does meanwhile."""
        entries = self._entries(FOLDER_FILTER, sorted(pending))
        owners = sorted(set(pending.values()))
        if len(pending) == 1:
            told = (f"Folders: {entries} of the folder filter is owned by {owners[0]}, who has not signed in to "
                    "PipesHub yet. Waiting for the folder owner to sign in to PipesHub — it'll sync automatically once "
                    "they join.")
        else:
            told = (f"Folders: {entries} of the folder filter are owned by users who have not signed in to PipesHub "
                    f"yet ({', '.join(owners)}). They'll sync automatically once those owners sign in to PipesHub.")
        if not set(pending) & set(self._chosen_pending_owners):
            return f"{told} No action is needed."
        return (f"{told} Until then the folder filter removes nothing: what was synced before stays and is kept up to "
                "date, and content outside the folders found is not newly synced.")

    def _left_out_message(self, left_out: Iterable[str], *, held: bool) -> str:
        removal = (
            "what was synced before is removed once every folder it names is found" if held
            else "what was synced before is removed"
        )
        return (f"Folders: {self._entries(FOLDER_FILTER, left_out)} of the folder filter are owned by users the owner "
                "filter leaves out, so nothing in them is synced. The folder filter still applies: content outside the "
                f"other folders it names is not newly synced, and {removal}. Change the owner filter to sync these "
                "folders, or remove them from the folder filter.")

    def _folders_told_path(self) -> str:
        return f"/services/connectors/{self.connector_id}/box/folder_filter_not_found"

    async def _report_held(self, *, full: bool, scope: BoxScope | None = None) -> None:
        """While a filter is held: one notice for each set of owners or folders not found, naming them by position, and
        on a full sync the card's item. The card item is set by full syncs only, as the walk's own item is: a run that
        sets any item replaces the card's list. ``scope``: the one to report (a full run's, located again after its
        walk); this run's by default. Chosen folders that add nothing, as the owner filter leaves their owners out, are
        told once too."""
        scope = scope or self._scope
        if full:
            # A folder held only while its owner signs in to PipesHub is told as a soft note, not as this item.
            replace_action_item(self, SCOPE_HELD_ITEM, ActionItem(
                code=SCOPE_HELD_ITEM,
                title=("Some folders in the Box folder filter were not found" if not scope.owners.missing
                       else "Some owners in the Box owner filter were not found"),
                message=self._held_message(scope),
            ) if scope.owners.missing or self._not_found_folders(scope) else None)
        await self._report_owners_held(scope)
        await self._report_folders_held(scope, await self._pending_owner_folders(scope), looked=full)

    async def _report_owners_held(self, scope: BoxScope) -> None:
        missing = scope.owners.missing
        if scope.owners.is_everything or frozenset(missing) == self._owner_state.told:
            return
        if missing:
            try:
                await self.notify(
                    type=NotificationType.CONNECTOR_WARNING,
                    severity=NotificationSeverity.WARNING,
                    title=f"{self.connector_instance_name or 'Box'}: owners in the owner filter were not found",
                    message=self._held_message(scope),
                )
            except Exception as e:
                # Told again on the next run.
                error_class.log_failure(self.logger, "box.scope.held_notice_failed", e, include_error_text=False)
                return
        state = replace(self._owner_state, told=frozenset(missing))
        if await self._walk_state.save_owner_scope(state):
            self._owner_state = state

    async def _report_folders_held(
        self, scope: BoxScope, pending: dict[str, str] | None = None, *, looked: bool = True,
    ) -> None:
        """The folders of the folder filter's In not found: told once, and again only when that set changes. Those
        found whose owner the owner filter leaves out: each told once while it stays so. Those whose owner has not
        signed in to PipesHub yet (``pending``; None when that is unknown this run), found or held for that owner: each
        told once, as a soft note, never as not found, while it stays so. ``looked``: this run looked for the folders
        not found among the users no walk reads (a full sync). A run that did not keeps a folder told as waiting for
        its owner, and still not found, as waiting: its owner may not have been kept, and only that look finds them.
        One a read this run found in the trash is not found, whatever was told before (``_chosen_trashed``)."""
        path = self._folders_told_path()
        try:
            state = await self.config_service.get_config(path, use_cache=False, keep_in_cache=False, raise_on_error=True)
        except Exception as e:  # the notice waits for a run that can read what was told
            error_class.log_failure(self.logger, "box.scope.held_notice_unread", e, include_error_text=False)
            return
        state = state if isinstance(state, dict) else {}
        told, told_left_out = sorted(state.get("told") or []), sorted(state.get("left_out") or [])
        told_pending: list[str] = sorted(str(f) for f in state.get("pending") or [])
        now = self._not_found_folders(scope)
        left_out = sorted(self._chosen_left_out & set(scope.folders.folder_ids) - set(scope.folders.missing))
        # When the active PipesHub users could not be read, what was told of the folders waiting for an owner stands.
        waiting: list[str] = told_pending if pending is None else sorted(pending)
        if not looked:
            still = set(told_pending) & set(now) - self._chosen_trashed
            now = [f for f in now if f not in still]
            waiting = sorted(set(waiting) | still)
        if told == now and told_left_out == left_out and told_pending == waiting:
            return
        name = self.connector_instance_name or 'Box'
        warning = (NotificationType.CONNECTOR_WARNING, NotificationSeverity.WARNING)
        notices: list[tuple[str, str, NotificationType, NotificationSeverity]] = []
        if now and told != now:
            notices.append((f"{name}: folders in the folder filter were not found", self._held_message(scope, now),
                            *warning))
        newly_pending = sorted(set(waiting) - set(told_pending))
        if pending and newly_pending:
            notices.append((f"{name}: folders waiting for their owner to sign in to PipesHub",
                            self._pending_owner_message({f: pending[f] for f in newly_pending}),
                            NotificationType.CONNECTOR_INFO, NotificationSeverity.INFO))
        newly_left_out = sorted(set(left_out) - set(told_left_out))
        if newly_left_out:
            notices.append((f"{name}: folders in the folder filter add nothing",
                            self._left_out_message(newly_left_out, held=bool(scope.folders.missing)), *warning))
        for title, message, kind, severity in notices:
            try:
                await self.notify(
                    type=kind,
                    severity=severity,
                    title=title,
                    message=message,
                )
            except Exception as e:
                error_class.log_failure(self.logger, "box.scope.held_notice_failed", e, include_error_text=False)
                return
        # ``pending`` is written only when it bears on this filter, so a filter that never waits on an owner keeps the
        # shape it always had.
        saved: dict[str, list[str]] = {"told": now, "left_out": left_out}
        if waiting or told_pending:
            saved["pending"] = waiting
        await self.config_service.update_config(path, lambda _current: saved, keep_in_cache=False)

    def folder_scope(self, sync_filters: FilterCollection | None) -> FolderIdScope:
        """Folder IDs as saved, or parsed from folder links (``scope.box_folder_id``)."""
        return BoxScope.from_filters(sync_filters).folders

    async def folder_ancestry(self, records: Sequence[Record]) -> dict[str, Ancestry | None]:
        """Each stored record's place, for the mixin's removal calls: among the folders, or, while the owner filter's
        removal runs (``_removing``), among the owners."""
        placement = self._removal_placement or _Placement(self, reads=True, seen=self._seen)
        if self._removing_owners:
            return await placement.owners(list(records), self._scope.owners)
        return await placement.folders(list(records))

    async def records_outside_sync_filters(self, records: list[Record], sync_filters: FilterCollection) -> SyncFilterCheck:
        """The folder filter's answer and the owner filter's, as the shared check gives each (``folder_id_scope``):
        out of either is outside; a record either cannot place is unsure. Under the owner filter's In, nothing is
        outside until a sync found every owner it names and applied it."""
        scope = BoxScope.from_filters(sync_filters)
        if scope.is_everything:
            return SyncFilterCheck()
        placement = _Placement(self, reads=True, seen={}, no_drive_unsure=True)
        if not scope.owners.is_everything:
            # A process that never synced knows no login: those runs learned are read.
            learned = await self._walk_state.read_owner_scope(scope.owners.key())
            placement.logins = {**learned.logins, **placement.logins}
        outside: set[str] = set()
        unsure: set[str] = set()
        for filter_key, part, placed in (
            (FOLDER_FILTER, scope.folders, placement.folders),
            (OWNER_FILTER, scope.owners, lambda rs: placement.owners(rs, scope.owners)),
        ):
            if part.is_everything:
                continue
            check = check_records(part, records, await placed(records))
            if part.exclude or not check.outside or await scope_applied(
                self.config_service, self.connector_id, part, filter_key=filter_key,
            ):
                outside |= check.outside
                unsure |= check.unsure
            else:
                unsure |= check.unsure | check.outside
        return SyncFilterCheck(frozenset(outside), frozenset(unsure - outside))

    async def _ensure_virtual_groups(self) -> None:
        """
        Creates 'stub' groups for Public and Organization-wide access.
        This fixes the "No user group found" warnings.
        """
        try:
            virtual_groups = []

            # 1. Public Group (For 'open' shared links)
            virtual_groups.append(AppUserGroup(
                app_name=self.connector_name,
                connector_id=self.connector_id,
                source_user_group_id="PUBLIC",
                name="Public (External)",
                org_id=self.data_entities_processor.org_id,
                description="Virtual group for content shared publicly via link"
            ))

            # 2. Organization Group (For 'company' shared links)
            org_group_id = f"ORG_{self.data_entities_processor.org_id}"
            virtual_groups.append(AppUserGroup(
                app_name=self.connector_name,
                connector_id=self.connector_id,
                source_user_group_id=org_group_id,
                name="Entire Organization",
                org_id=self.data_entities_processor.org_id,
                description="Virtual group for content shared with the entire company"
            ))

            # Upsert them (Empty member list [] because they are virtual)
            await self.data_entities_processor.on_new_user_groups(
                [(g, []) for g in virtual_groups]
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"Failed to create virtual groups: {e}")
            self._mark_read_incomplete(e)

    @reports_failed_sync("Box")
    async def run_sync(self) -> None:
        """
        Smart Sync: Decides between Full vs. Incremental based on cursor state.
        """
        async with self._one_sync_at_a_time(), self._governed_run(), self._reported_run():
            ended = False
            try:
                await self._run_sync()
                ended = True
            finally:
                await self._place_what_the_run_could_not_vouch_for(ended=ended)
                await self._withhold_content_hidden_this_run()

    @asynccontextmanager
    async def _reported_run(self) -> AsyncGenerator[None, None]:
        """The run whose outcome ``reports_failed_sync`` reports: what it learned starts empty, and it ends honestly
        (``_end_run_honestly``). A run inside another is part of that one."""
        if self._reporting_run:
            yield
            return
        self._run_failures, self._run_notes, self._throttled_causes = {}, {}, set()
        self._waits_told = False
        self._reporting_run = True
        try:
            yield
            await self._end_run_honestly()
        finally:
            self._reporting_run = False

    async def _end_run_honestly(self) -> None:
        """A run that could not read what it needed does not end as a success, and says so to its owner. What the next sync
        reads again ends it partial (``_note_unread``). It fails when only an admin can bring back what no sync can do
        without: a refused sign-in raises ``ReconnectRequiredError`` (from ``reports_failed_sync``), a refused list or a
        refusal of all content ``BoxSyncIncompleteError``. Either way everything else is done first, what was read is kept
        and nothing unread is unlinked. A run that did not read all of Box and told nothing is counted, and the owner told
        after a few in a row."""
        if self._sign_in_refused:
            await self._tell_to_reconnect()
            return
        await self._tell_what_waits_for_a_full_sync()
        # A throttled run sends no notice of its own (``rate_limited``), so it is set only when the 429s are all there
        # is to tell: a refused scope in the same run is still named, without the lines the 429s caused.
        told = [text for cause, text in [*self._run_failures.items(), *self._run_notes.items()]
                if cause not in self._throttled_causes]
        if self._throttled_causes and not told:
            self.run_state.rate_limited = True
        for text in told:
            self.run_state.note(text)
        refused = {cause for cause, text in self._run_failures.items() if cause == "content" or _REAUTHORIZE in text}
        if refused:
            # The connector's card shows this text, and takes its headline and advice from the code.
            # What decides the headline comes first: the card keeps 300 characters.
            failed = sorted(self._run_failures.items(), key=lambda f: f[0] not in refused)
            error = BoxSyncIncompleteError(" ".join([*(text for _, text in failed), *self._run_notes.values()]))
            error.sync_error_code = SyncErrorCode.PERMISSION
            raise error
        left_out = [*self._run_failures.values(), *self._run_notes.values()]
        if not left_out:
            forget_notices(self, RECONNECT, INCOMPLETE, SYNC_FAILED)
            left_out = self._unread_parts()
        if left_out:
            self.last_sync_summary = {"skipped": " ".join(left_out)}  # the card shows it, a 429 too
        await self._count_incomplete_run()
        self._note_unread()
        log_sync_finished(self.logger, "Box")

    def _unread_parts(self) -> list[str]:
        """What a run with nothing else to tell left unread (``_note_unread``, ``full_sync_coverage``), for the card."""
        accounts = self._accounts_unread | self._roots_unread
        return [text for left, text in (
            (accounts, f"This sync could not read all files and folders of the Box user {_ids(accounts)}, so some may be "
                       "missing from search or out of date."),
            (self._stream_unread or self._share_history_owed, "Box has more changes than one sync reads."),
            (self._walk_unfinished, "This sync did not get through all of Box."),
            (self._place_unknown, "Box did not show which folder some items are in now."),
            (not self._read_complete or self._roots_unknown, "The sync log names what was not read."),
        ) if left]

    @property
    def kept_unread_access(self) -> bool:
        """The platform's question after a full sync that did not fail: whether an access limit set while there was no licence
        stays. It does after a run that could not read or keep all it needed."""
        return bool(self._run_failures)

    async def _tell_what_waits_for_a_full_sync(self) -> None:
        """The items no scheduled run will read, as this run left the stored marks: told by every run while any is left, in
        the same words, so the repeat backoff keeps it to one notice a window. Asked once a run: ``run_sync`` decides by it
        whether an unlink follows, so a second read must not fail the run after that."""
        if self._waits_told:
            return
        self._waits_told = True
        marks = EventReconciler(self)
        if not await marks.load():
            self._changes_not_kept()
            return
        if held := marks.held_items():
            self._run_failures.setdefault("owner_walks", (
                f"{held} new or changed Box item(s) wait for a manual Full sync: reading their owner's files again "
                f"reached a sync's limit of {OWNER_WALK_CALLS_PER_RUN} Box calls."))
        if away := marks.out_of_reach_items():
            self._run_failures.setdefault("owners_away", (
                f"{away} new or changed Box item(s) wait for a manual Full sync: their owner can no longer sign in to "
                "Box, so only a Full sync reads them, through the people they are shared with."))

    def _poll_streak_path(self) -> str:
        return f"/services/connectors/{self.connector_id}/box_poll_refusals"

    async def _poll_streak(self) -> dict[str, object]:
        """The poll's refusal streak: settled refusals in a row (``runs``), whether it walked (``walked``) and when a full
        sync was asked for after a lost position (``asked``). Kept in KV, so a restart neither starts the count again nor
        walks or asks twice. Raises when the store cannot be read."""
        stored = await self.config_service.get_config(
            self._poll_streak_path(), use_cache=False, keep_in_cache=False, raise_on_error=True,
        )
        stored = stored if isinstance(stored, dict) else {}
        return {"runs": stored["runs"] if isinstance(stored.get("runs"), int) else 0, "walked": stored.get("walked") is True,
                "asked": stored["asked"] if isinstance(stored.get("asked"), int) else 0}

    async def _count_poll_refusal(self) -> bool:
        """Count a settled refusal of the position: whether it is the one that walks, the second in a row of a streak
        that has not walked. A store fault counts nothing and walks nothing (the run ends as it would)."""
        try:
            streak = await self._poll_streak()
            streak["runs"] += 1
            walks = streak["runs"] >= POLL_REFUSALS_BEFORE_WALK and not streak["walked"]
            streak["walked"] = streak["walked"] or walks
            await self.config_service.update_config(self._poll_streak_path(), lambda _c: streak, keep_in_cache=False)
        except Exception as e:
            error_class.log_failure(self.logger, "box.poll_refusals.count_failed", e, include_error_text=False)
            return False
        self._streak_cleared = False
        return walks

    async def _poll_answered(self) -> None:
        """Box answered a poll: the streak ends. Read once a run, not once a process: another process of this connector
        may have counted a refusal since."""
        if self._streak_cleared:
            return
        try:
            streak = await self._poll_streak()
            if any(streak.values()):
                await self.config_service.delete_config(self._poll_streak_path())
        except Exception as e:
            error_class.log_failure(self.logger, "box.poll_refusals.count_failed", e, include_error_text=False)
            return
        self._streak_cleared = True

    async def _may_walk(self, owed: OwedWalk) -> bool:
        """Whether this run walks all of Box. A walk costs a call for every item, so a scheduled run takes the anchor
        first and walks only once the stream will let the walk settle: never while Box refuses the stream (403), and
        not again in a refusal streak of the position that walked already. A manual Full sync always walks, and a walk
        resumed from its checkpoint has its anchor."""
        if self.data_entities_processor.full_sync_running(self.connector_id) is True:
            return True
        checkpoint = await self._walk_state.read_checkpoint()
        if checkpoint is not None and self._resumable(owed, checkpoint):
            return True
        self._anchor_taken = await self._take_anchor()
        refusal = self._anchor_refusal
        if self._anchor_taken is not None or refusal is None:
            return True
        if refusal.status == 403:
            self.logger.warning("box.walk.held_events_refused")
            return False
        if refusal.status in _SETTLED_POLL_ANSWERS:
            # A walk with no anchor cannot take the stream on after it, so the run ends partial either way.
            self._failed_read("events", refusal, "Box's event stream could not be read, so changes made in Box are "
                              "not applied until it can be")
            if await self._count_anchor_refusal():
                self.logger.warning("box.walk.held_position_refused", extra={"status": refusal.status})
                return False
        return True

    async def _count_anchor_refusal(self) -> bool:
        """A refused anchor joins the poll's refusal streak: whether that streak walked already, which holds this walk.
        The first refusal walks once and marks the streak walked. A store fault holds the walk, the cheaper mistake."""
        try:
            streak = await self._poll_streak()
            if streak["walked"]:
                return True
            streak["walked"] = True
            await self.config_service.update_config(self._poll_streak_path(), lambda _c: streak, keep_in_cache=False)
        except Exception as e:
            error_class.log_failure(self.logger, "box.poll_refusals.count_failed", e, include_error_text=False)
            return True
        self._streak_cleared = False
        return False

    def _incomplete_runs_path(self) -> str:
        return f"/services/connectors/{self.connector_id}/box_incomplete_runs"

    async def _count_incomplete_run(self) -> None:
        """Runs in a row that ended without reading all of Box and told nothing else: at ``INCOMPLETE_RUNS_BEFORE_NOTICE``
        the owner is told once, and a run that reads everything starts the count again. Runs held back on purpose (a
        filter or the account list held, a walk stopped at the cap) have notices of their own and are not counted. Kept
        in KV so a restart neither repeats the notice nor loses the count; a store fault never fails the run."""
        if self._run_failures or self._run_notes or self._accounts_held or self._scope.held:
            return
        complete = self._read_complete
        try:
            stored = await self.config_service.get_config(
                self._incomplete_runs_path(), use_cache=False, keep_in_cache=False, raise_on_error=True,
            )
            stored = stored if isinstance(stored, dict) else {}
            before = {"runs": stored.get("runs") if isinstance(stored.get("runs"), int) else 0,
                      "told": stored.get("told") is True}
            runs, told = (0, False) if complete else (before["runs"] + 1, before["told"])
            kept = {"runs": runs, "told": told or runs >= INCOMPLETE_RUNS_BEFORE_NOTICE}
            if kept == before:
                return
            await self.config_service.update_config(self._incomplete_runs_path(), lambda _c: kept, keep_in_cache=False)
        except Exception as e:
            error_class.log_failure(self.logger, "box.incomplete_runs.count_failed", e, include_error_text=False)
            return
        if kept["told"] and not before["told"]:
            self.logger.warning("box.incomplete_runs.told", extra={"runs": runs})
            try:
                await self.notify(
                    type=NotificationType.CONNECTOR_WARNING,
                    severity=NotificationSeverity.WARNING,
                    title=self._notification_title("sync keeps ending without reading all of Box"),
                    message=(f"The last {INCOMPLETE_RUNS_BEFORE_NOTICE} syncs could not read part of Box, so some changes "
                             "may not be in search, and access Box removed may stay until a sync reads everything. "
                             "Each sync tries again; if this keeps happening, check that the Box app can still read "
                             "every user's content."),
                )
            except Exception as e:
                self.logger.warning("box.incomplete_runs.notice_failed", extra={"error_class": type(e).__name__})

    async def _place_what_the_run_could_not_vouch_for(self, *, ended: bool) -> None:
        """Once nothing more of the run is read:
        - each walk writes again at the top what it placed anew under a stored folder whose grants a re-read or a sweep
          of this run could not vouch for (``BoxWalk.unplace_under``);
        - a moved record left to a platform full run's unlink (``_reread_owned_records``) is written where it is now
          when the run ends without one: an error, a refused sign-in, or a read the unlink will not trust (``full_sync_coverage``);
        - a share whose end date had passed when the run started, and that the run did not settle, keeps no grant
          (``_end_shares_left_unread``), and a schedule of end dates the run could not read or write is reported
          (``_report_end_dates``).
        A failed write is logged; the next run reads them again. A full walk places its arrivals before it settles
        (``_unplace_under_unvouched``), so here only the walks of a run that ended before that are left."""
        if failed := await self._unplace_under_unvouched():
            await self._owe_arrivals(failed, self._walk_checkpoint, save=True)
        # A run Box refused the app's sign-in in fails (``run_sync``), so no unlink follows it, whatever its coverage says: a
        # re-read keeps its own gaps out of the run's.
        ended = ended and not self._sign_in_refused
        try:
            await self._settle_asks(ended=ended)
        except Exception as e:
            # The counts stay as they were; the next run counts again.
            error_class.log_skipped_failure(self.logger, "box.sweep.asks_settle_failed", e, include_error_text=False)
        await self._end_shares_left_unread()
        await self._report_end_dates()
        if ended:
            await self._tell_what_waits_for_a_full_sync()
        # Last, once nothing more can change the coverage by which the platform decides on its unlink.
        # ``_unplaced`` holds what a platform run's re-read set aside and ``_write_unplaced`` did not write.
        moved, self._moved_left_to_unlink, self._unplaced = [*self._moved_left_to_unlink, *self._unplaced], [], []
        try:
            if moved and not (ended and self.full_sync_coverage().complete):
                await self._write_rereads(moved, [])
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.placement_check.failed", e, include_error_text=False)

    async def _unplace_under_unvouched(self) -> set[str]:
        """Each walk of the run writes again at the top what it placed anew under a stored folder whose grants a re-read
        or a sweep of this run could not vouch for (``BoxWalk.unplace_under``). The ids it could not write there: they
        stay under that folder, and the read is incomplete."""
        walks, self._walks_this_run = self._walks_this_run, []
        unvouched, self._unvouched = self._unvouched, set()
        failed: set[str] = set()
        for walk in walks if unvouched else ():
            try:
                if unplaced := await walk.unplace_under(unvouched):
                    self.logger.info("box.walk.unplaced_under_unvouched", extra={"records": len(unplaced)})
                failed |= walk.unplace_failed
            except Exception as e:
                error_class.log_skipped_failure(self.logger, "box.placement_check.failed", e, include_error_text=False)
                failed |= set(walk.arrivals)
        if failed:
            self._read_complete = False
        return failed

    async def _run_sync(self) -> None:
        self._start_run()
        self.logger.info("🔍 [Smart Sync] Checking sync state...")

        await self._load_scope()
        await self._attributes.load()

        # 1. Check if we have an existing cursor, and whether a walk is owed
        key = "event_stream_cursor"

        try:
            cursor_data = await self.box_cursor_sync_point.read_sync_point(key)
            owed = await self._walk_state.read_owed()
        except Exception as e:
            # A first run reads an empty dict; treating a failed read as one would re-anchor
            # at "now" and drop every event since the stored position.
            self.logger.warning(f"[Smart Sync] Could not read the saved event-stream position; skipping this run: {e}")
            raise
        if not (cursor_data and cursor_data.get("cursor")) and owed.position is not None and not owed.walk_reasons:
            # Marks that narrow access are pending: the position is kept under v2 alone, so a build rolled back to
            # walks, and this one reads on from it.
            cursor_data = owed.position.as_v1(owed.scope_key)

        # 2. DECISION LOGIC
        if cursor_data and cursor_data.get("cursor"):
            cursor_val = cursor_data.get("cursor")
            cursor_updated_at_ms = cursor_data.get("cursor_updated_at")
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            retention_ms = self.BOX_EVENT_STREAM_RETENTION_DAYS * 24 * 3600 * 1000

            if cursor_updated_at_ms is not None and (now_ms - cursor_updated_at_ms) < retention_ms:
                if not owed.walk_reasons and await self._walk_state.repair_done() is False:
                    # No walk has completed under this build: the first one places again what an earlier build
                    # stored with no parent, before any change is applied from events.
                    owed.reasons.add(V2_REPAIR)
                if not owed.walk_reasons and (cursor_data.get("scope_key") or "") != self._scope.key():
                    # Content a widened filter now takes in is found only by a walk.
                    owed.reasons.add(SCOPE_CHANGED)
                if not owed.walk_reasons:
                    self.logger.info(f"✅ [Smart Sync] Found existing cursor: {cursor_val} (within retention window)")
                    self.logger.info("🚀 [Smart Sync] Switching to INCREMENTAL SYNC path.")
                    await self.run_incremental_sync()
                    if not self._stream_gap:
                        return
                    # Box refused the stream position: a walk in this run, from an anchor taken now.
                    owed = OwedWalk({GAP})
                    await self._walk_state.owe(owed)
                else:
                    self.logger.info("⚪ [Smart Sync] A walk is owed", extra={"walk_reasons": sorted(owed.reasons)})
            else:
                self.logger.info(
                    f"⚪ [Smart Sync] Cursor too old or missing timestamp (> {self.BOX_EVENT_STREAM_RETENTION_DAYS} days). "
                    "Box retains events only 2 weeks. Starting FULL SYNC."
                )
                owed.reasons.add(GAP)

        # One the platform runs, or this connector's first: it says at once what it could not read. Any other walk
        # catches up on what an earlier run left, and says so after a few in a row (``_count_incomplete_run``).
        is_full_sync = self.data_entities_processor.full_sync_running(self.connector_id) is True or not (
            owed.walk_reasons or (cursor_data and cursor_data.get("cursor"))
        )

        # NO CURSOR OR CURSOR TOO OLD: PROCEED WITH FULL SYNC
        if not (cursor_data and cursor_data.get("cursor")):
            self.logger.info("⚪ [Smart Sync] No cursor found. Starting FULL SYNC & Anchoring.")

        # SYNC RESOURCES (Full Scan)
        self._read_complete = True
        self._walk_covered = False
        self._place_unknown = False
        # A refused stream position leads here in the same run, and this path reads every account again.
        self._stream_unread, self._roots_unknown = False, False
        self._accounts_unread, self._roots_unread = frozenset(), frozenset()
        reconciler = EventReconciler(self)
        marks_loaded = await reconciler.load()
        if marks_loaded:
            await self._retry_kept_removals(reconciler)
        # The user and group lists need no event stream: a walk held below still applies who Box removed.
        self.logger.info("📦 [Full Sync] Syncing users...")
        users = await self._sync_users(full_sync=True)
        if await self._stopped_by_refused_sign_in():
            return
        await self.data_entities_processor.on_new_app_users(users)
        self._find_chosen_owners()

        self.logger.info("📦 [Full Sync] Creating virtual groups...")
        await self._ensure_virtual_groups()

        self.logger.info("📦 [Full Sync] Syncing user groups...")
        await self._sync_user_groups()
        if await self._stopped_by_refused_sign_in():
            return
        await self._write_folders_above_chosen()

        await self._withhold_hidden_content()
        if marks_loaded:
            # Narrowing goes first, before any step of the walk, so a walk that cannot run or finish holds nothing
            # back. The changes since an unfinished walk's anchor are read now (an unrelated fault may keep that
            # walk unfinished for runs), and every narrowing mark, those kept in KV across a platform full sync's
            # prep among them, is applied: a walk that cannot read an item keeps what is stored. What widens waits
            # for the walk.
            unfinished = await self._walk_state.read_checkpoint()
            if unfinished is not None and self._resumable(owed, unfinished):
                await self._read_events_since_anchor(reconciler, unfinished.anchor)
            await self._owe_due_expiries(reconciler, read_first=self._read_complete)
            if reconciler.marks and self._read_complete:
                await reconciler.apply(narrowing_only=True)
            await reconciler.save()
        if await self._stopped_by_refused_sign_in():
            return
        if not await self._may_walk(owed):
            return

        self.logger.info("📦 [Full Sync] Syncing user drives...")
        readers = await self._pipeshub_emails()
        walked = {u.source_user_id for u in await self._users_to_walk(users, readers)}
        # The walk's anchor is taken when it starts (or kept from the run that started it): it reads Box as it is,
        # so the changes it may miss all come after the anchor, and the event stream replays them afterwards.
        self._walk_reasons = set(owed.reasons)
        checkpoint = self._walk_checkpoint = await self._start_walk(owed)
        self._walk_after_gap = checkpoint.after_gap
        restored = await self._owed_a_restore(walked, checkpoint)
        lists_read, self._read_complete, self._unread_answer = self._read_complete, True, None
        unwalked = await self._sync_record_groups(users, walked=walked - restored)
        if await self._stopped_by_refused_sign_in():
            return

        self.logger.info("📦 [Full Sync] Syncing user files and folders...")
        walk = await self._walk_users(users, readers, checkpoint, keeps_roots=lists_read and self._read_complete)
        if await self._stopped_by_refused_sign_in():
            return
        if is_full_sync:
            self._tell_what_a_full_sync_lost(walk, checkpoint)
        self._read_complete = lists_read and self._read_complete
        if restored:
            unwalked = {k: v for k, v in unwalked.items() if k not in restored}
        reread = await self._reread_returning_accounts(users, unwalked, walk.reached)
        if await self._stopped_by_refused_sign_in():
            return
        if restored:
            await self._restore_newly_linked(users, only=restored)
            if await self._stopped_by_refused_sign_in():
                return
        # A full sync that does not sweep is incomplete (a walk not finished, a read incomplete, or one resumed past
        # finished roots), so its unlink takes nothing the sweep would rescue.
        if walk.report.finished and self._read_complete and not checkpoint.swept:
            # What it writes is read by every PipesHub user, active or not, as the re-read's is. A failed read fails the run.
            everyone = await self._pipeshub_emails(everyone=True)
            checkpoint.swept = await self._sweep_unreached(users, walk, everyone, skip=reread | restored)
            if await self._stopped_by_refused_sign_in():
                return
        reported = await self._apply_found_after_walk()
        await self._remove_out_of_scope(full_pass=True)
        await self._remove_filtered_files()
        await self._save_owner_state()
        await self._report_held(full=True, scope=reported)

        if reread or restored:
            # Their restore may have kept marks of its own since these were read.
            reconciler._loaded = False
        self.logger.info("📦 [Full Sync] Replaying the share history...")
        # This walk listed every walked account's root: an owner walk owed for one settles with it, not walked again.
        # Not one of an owner whose root an earlier run of this walk finished: that root was not read in this run.
        covered = walk.report.finished and self._read_complete
        skipped = frozenset(walk.current_owner(r) for r in walk.report.roots_skipped) if covered else frozenset()
        read_now = walked - skipped - self._refused_ids if None not in skipped else set()
        self._owner_walks.update({box_id: covered for box_id in read_now if box_id not in self._owner_walks})
        self._full_walk_covered, self._owners_skipped = covered, skipped
        self._full_walk_started_at = checkpoint.started_at
        await self._replay_share_history(reconciler, walk.reached)
        if await self._stopped_by_refused_sign_in():
            return
        await self._settle_owner_edges(full_sync=True)
        if failed := await self._unplace_under_unvouched():
            # The walk does not settle, and a resumed one would skip the roots that hold these, and its sweep, which
            # finds the folders it cannot vouch for: it is done again in full, these counted as arrived.
            checkpoint.arrivals = sorted(set(checkpoint.arrivals) | failed)
            checkpoint.completed_roots, checkpoint.swept = [], False
            await self._owe_arrivals(failed, checkpoint)
        await self._write_unplaced()
        # A walk that goes on next run comes back to a refused account's roots itself (``BoxWalk._walk_root``).
        settles = walk.report.finished and self._read_complete
        if await self._owe_what_box_refused(accounts=self._refused_ids & await self.in_pipeshub() if settles else ()):
            checkpoint.refused = {}                                   # their own marks owe them now
        # In scope all the same: their read is owed by its own mark, not by their being new.
        walk.in_scope_ids |= walked & self._refused_ids
        await self._finish_walk(walk, checkpoint)
        # Only a walk that listed every root in this run read every item with this run's fields.
        await self._attributes.finish(complete=settles and not walk.report.roots_skipped)

    async def raise_seer_marks(self, box_ids: list[str], trigger: str) -> bool:
        """Owe these users a read of their root (an event added them to a group that holds a share, say): the next run
        walks what it shows that the graph does not hold. Whether the store now holds what is owed."""
        marks = await self._walk_state.read_marks()
        if marks is None:
            return False
        had_any = bool(marks)
        for box_id in map(str, box_ids):
            held = marks.get(box_id)
            if held is None or held == trigger:
                marks[box_id] = trigger
            elif LEFT_TRIGGER in (held, trigger):
                # Owed both: the walk of what the graph lacks, and the check of what their "Shared with Me" holds.
                marks[box_id] = WALK_AND_LEFT_TRIGGER
        return await self._walk_state.save_marks(marks, had_any=had_any)

    async def _run_seer_marks(self, users: list[AppUser]) -> None:
        """Each user owed a read of their root (newly in scope since the last run, or raised by ``raise_seer_marks``):
        the top-level items there the graph does not hold are walked, owner first. A mark is kept until its walk
        completes, and its failures stay apart from the event batch's, as a restore's do. An account Box would not let
        the app act as in this run is still read for: its mark waits."""
        if not self._user_list_complete or self._app_refused:
            return
        self._roots_unknown = True
        try:
            readers = await self._pipeshub_emails()
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.seer_marks.users_read_failed", e, include_error_text=False)
            return
        in_scope = await self._users_to_walk(users, readers)
        scope_now = {u.source_user_id for u in in_scope} | {
            u.source_user_id for u in users
            if u.source_user_id in self._refused_ids and u.email and u.email.lower() in readers
        }
        previous = await self._walk_state.read_scope()
        marks = await self._walk_state.read_marks()
        if marks is None:
            return
        self._roots_unknown = False
        had_any = bool(marks)
        newly_owed: set[str] = set()
        if previous is not None:
            # An account linked anew is read by its restore (_restore_newly_linked).
            for box_id in sorted(scope_now - previous - set(self._newly_linked_ids)):
                if box_id not in marks:
                    newly_owed.add(box_id)
                marks.setdefault(box_id, "in_scope")
        for box_id in [b for b in marks if b not in scope_now]:
            # No longer a PipesHub user who can be acted as: nobody to read for.
            marks.pop(box_id)
        marks_saved = False
        if marks:
            marks_saved = await self._walk_state.save_marks(marks, had_any=had_any)
            had_any = True
            service_account_id = await self.data_source.service_account_id()
            for user in sorted(in_scope, key=lambda u: u.source_user_id):
                if user.source_user_id not in marks or self._sign_in_refused:
                    continue
                run_complete = self._read_complete
                self._read_complete = True
                try:
                    walk = BoxWalk(self, in_scope, self._linked_users, service_account_id, budget=self._walk_budget)
                    trigger = marks[user.source_user_id]
                    if trigger == LEFT_TRIGGER:
                        # Only their root is listed: what it shows is in the graph already, or a removal took it.
                        await walk.list_roots([user])
                    else:
                        await walk.run([user], only_unstored=True)
                    settled = await self._settle_shared_with_me(
                        user, walk, unlink=trigger in (LEFT_TRIGGER, WALK_AND_LEFT_TRIGGER),
                    )
                    if (
                        settled and self._read_complete and not walk.report.stopped
                        and self._may_act_as(user.source_user_id)
                    ):
                        marks.pop(user.source_user_id)
                        self._roots_unread -= {user.source_user_id}
                        if walk.report.places_missed - self._known_refused:
                            # Read once more in the next run: by then the account of who was missed is owed.
                            marks[user.source_user_id] = "shared_with"
                    else:
                        self._roots_unread |= {user.source_user_id}
                except Exception as e:
                    self._roots_unread |= {user.source_user_id}
                    error_class.log_skipped_failure(
                        self.logger, "box.seer_marks.walk_failed", e, include_error_text=False,
                        source_user_id=user.source_user_id,
                    )
                finally:
                    self._read_complete = run_complete
        marks_saved = await self._walk_state.save_marks(marks, had_any=had_any) or marks_saved
        if newly_owed & marks.keys() and not marks_saved:
            # The new scope would hide that these are owed a read: the next run owes them again from the old scope.
            return
        await self._walk_state.save_scope(scope_now)

    async def _settle_shared_with_me(self, user: AppUser, walk: BoxWalk, *, unlink: bool) -> bool:
        """The user's "Shared with Me" made to hold what their root, just listed to its end, shows of others' that the
        graph holds: a join or a new share puts a stored item there, which the walk of what the graph lacks does not
        write. ``unlink``: a group or a share was taken from them, so what it holds that their root no longer shows
        leaves it; what they still see there through another share or group stays. Whether it was done: only a root
        listed to its end says what is there."""
        box_id = user.source_user_id
        at_root = walk.roots_listed.get(box_id)
        if at_root is None or not user.email:
            return False
        # A share of theirs that passed its end date leaves it, though a root listing behind Box's removal still shows it.
        at_root = set(at_root) - self._expiries.ended_at_root.get(box_id, set())
        group = f"0S:{user.email.lower()}"
        # Not the user's own, nor a hidden owner's (the walk's discovery leaves those out and knows no owner for them).
        shared = sorted(i for i in at_root if walk.current_owner(i) not in (None, box_id))
        linked = unlinked = 0
        try:
            if shared:
                linked = await self.data_entities_processor.link_shared_records(self.connector_id, group, shared)
            if unlink:
                unlinked = await self.data_entities_processor.unlink_shared_records_except(
                    self.connector_id, group, at_root,
                )
        except Exception as e:
            error_class.log_skipped_failure(
                self.logger, "box.shared_with_me.settle_failed", e, include_error_text=False, source_user_id=box_id,
            )
            return False
        self.logger.info(
            "box.shared_with_me.settled", extra={"source_user_id": box_id, "linked": linked, "unlinked": unlinked},
        )
        return True

    async def _take_anchor(self) -> Anchor | None:
        """The event stream's position now, where the events after a walk that starts now begin."""
        try:
            response = await self.data_source.events_get_events(
                stream_type='admin_logs_streaming',
                stream_position='now',
                limit=1
            )
            self._anchor_refusal = None if response.success else response
            if response.success:
                next_stream_pos = self._to_dict(response.data).get('next_stream_position')
                if next_stream_pos:
                    self.logger.info(f"⚓ [Smart Sync] Anchoring Event Stream at: {next_stream_pos}")
                    return Anchor(str(next_stream_pos), int(datetime.now(timezone.utc).timestamp() * 1000))
                self.logger.warning("⚠️ [Smart Sync] Anchoring Warning: 'next_stream_position' not found.")
            else:
                self._mark_read_incomplete(response)
                if response.status == 403:
                    # Without an anchor the walk never settles: only a manual Full sync walks until this is fixed.
                    self._refused_scope("events", response, "Manage enterprise properties", _EVENTS_REFUSED, fails=True)
        except Exception as e:
            self.logger.warning(f"❌ [Smart Sync] Failed to anchor event stream: {e}", exc_info=True)
        return None

    async def _start_walk(self, owed: OwedWalk) -> WalkCheckpoint:
        """Resume the walk an earlier run left unfinished, or start a new one at a new anchor. Only an unfinished walk
        resumes: any other reason (a gap, or one a newer build wrote) starts a new walk, which walks every root itself.
        A platform full sync's prep deletes the sync points but not the checkpoint, so it resumes too, and then reports
        itself incomplete (``full_sync_coverage``)."""
        checkpoint = await self._walk_state.read_checkpoint()
        if checkpoint is not None and self._resumable(owed, checkpoint):
            self.logger.info("box.walk.resumed", extra={"roots_done_before": len(checkpoint.completed_roots)})
            self._refused_listings.update({folder: (who[0], who[1:]) for folder, who in checkpoint.refused.items() if who})
        else:
            if owed.unknown_reasons:
                self.logger.info("box.walk.unknown_reasons", extra={"walk_reasons": sorted(owed.unknown_reasons)})
            anchor, self._anchor_taken = self._anchor_taken, None
            checkpoint = WalkCheckpoint.new(anchor or await self._take_anchor(), self._scope.key())
            checkpoint.after_gap = owed.after_gap or GAP in owed.reasons
        checkpoint.arrivals = sorted(set(checkpoint.arrivals) | set(owed.arrivals))
        await self._walk_state.owe(checkpoint.owed())
        if checkpoint.anchor is not None:
            await self._walk_state.save_checkpoint(checkpoint)
        return checkpoint

    def _resumable(self, owed: OwedWalk, checkpoint: WalkCheckpoint) -> bool:
        """Whether the owed walk resumes this checkpoint: only an unfinished walk does, of the same generation."""
        return (
            checkpoint.anchor is not None
            and owed.reasons <= {WALK_INCOMPLETE}
            and owed.generation in (None, checkpoint.generation)
            # A walk under other filters skipped what these may take in, or wrote what they leave out.
            and checkpoint.scope_key == self._scope.key()
            # Saved before a placement that failed, whose own save then failed too: resumed, it would skip the roots
            # and the sweep that place those arrivals again.
            and set(owed.arrivals) <= set(checkpoint.arrivals)
        )

    async def _owe_arrivals(
        self, failed: set[str], checkpoint: Optional[WalkCheckpoint] = None, *, save: bool = False,
    ) -> None:
        """Arrivals a walk could not write at the top, kept on the owed walk as well as on its checkpoint, either of
        whose writes can fail: the next walk then does not resume a checkpoint that lacks them (``_resumable``) and
        counts them as arrived. Only while a walk is owed: an incremental run owes none, and owing one would drop its
        position. ``save``: the run ends before ``_finish_walk``, which would save the checkpoint."""
        if checkpoint is not None and save:
            checkpoint.arrivals = sorted(set(checkpoint.arrivals) | failed)
            checkpoint.completed_roots, checkpoint.swept = [], False
            if checkpoint.anchor is not None:
                await self._walk_state.save_checkpoint(checkpoint)
        try:
            if checkpoint is not None:
                owed = checkpoint.owed()
            elif not (owed := await self._walk_state.read_owed()).walk_reasons:
                return
            owed.arrivals = sorted(set(owed.arrivals) | failed)
            await self._walk_state.owe(owed)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.walk.arrivals_not_owed", e, include_error_text=False)

    async def _retry_kept_removals(self, reconciler: Optional[EventReconciler] = None) -> None:
        """Removals kept on marks from earlier runs (the graph refused them, or could not find the grantee) are graph
        writes only: tried first in every run, before anything reads Box, so neither a Box outage, a refused sign-in,
        an unreadable user list nor a walk that cannot run holds them back."""
        if reconciler is None:
            reconciler = EventReconciler(self)
            if not await reconciler.load():
                return
        if any(m.revocations for m in reconciler.marks.values()):
            await reconciler.retry_revocations()
            await reconciler.save()

    async def _owe_due_expiries(self, reconciler: EventReconciler, *, read_first: bool) -> None:
        """Every share whose end date had passed when the run started (so that no read of this run, written late, holds it)
        becomes a mark on its item, read again owner first; a grant that read does not settle goes provisionally
        (``ExpirySchedule.hand_over``). ``read_first`` False: no mark is applied this run (a stale group list), so the
        grants go at once. Unlicensed, nothing is read or removed: they stay owed."""
        if await self._copies_no_source_access():
            return
        if due := await self._expiries.due(self._expiries.started_s):
            self._owe_expired(reconciler, due, read_first=read_first)

    def _owe_expired(
        self, reconciler: EventReconciler, due: Mapping[str, tuple[expiry.Expiry, ...]], *, read_first: bool,
    ) -> None:
        """Soonest first, up to the run's cap (``expiry.EXPIRY_READS_PER_RUN``), each item is marked to be read again;
        the rest wait for a later run with their grants removed (``ExpirySchedule.hand_over``)."""
        read, rest = self._expiries.within_cap(due)
        for item_id in read:
            held = reconciler.marks.get(f"item:{item_id}")
            if held is None:
                reconciler._add(Mark('item', item_id, acl=True, narrowing=True, event_type=EXPIRY_PASSED))
            else:
                # Kept with its attempts: a mark already pending reads the item, and is no longer given up.
                held.acl, held.narrowing = True, True
        self._expiries.owe({i: due[i] for i in read}, reconciler, read_first=read_first)
        self._expiries.owe({i: due[i] for i in rest}, reconciler, read_first=read_first, read=False)
        self.logger.info("box.expiry.passed", extra={"items": len(read), "items_waiting": len(rest), "read_first": read_first})

    async def _end_shares_left_unread(self) -> None:
        """A run that stopped before it read the items whose shares had ended when it started (Box refused the app's
        sign-in, or did not give the user list), or could not settle them, still leaves those shares no grant: they go
        now, graph only, and the marks stored read the items once Box answers, which gives back a share whose date Box
        moved. Not in a run that is being cancelled (its lease may be another process's now). Unlicensed, nothing goes."""
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            return
        try:
            # The marks first: they may keep end dates that no key of the schedule could take (``ExpirySchedule.adopt``).
            reconciler = EventReconciler(self)
            marks_loaded = await reconciler.load()
            if not marks_loaded:
                self._expiries.elsewhere_unread = True
            # The schedule either way: a key the store cannot read is reported (``_report_end_dates``).
            due = await self._expiries.due(self._expiries.started_s, owed_too=True)
            if not marks_loaded or not due or await self._copies_no_source_access():
                return
            self._owe_expired(reconciler, due, read_first=False)
            await reconciler.save()
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.expiry.end_failed", e, include_error_text=False)

    async def _report_end_dates(self) -> None:
        """What reading items again for their end dates cost the run; the shares its reads found past their date and
        still listed by Box, which give no access (``expiry.passed``), so that the owner can act on those meant to go
        on; and whether it could read and write the end dates. A run that could not ends partial, and says so in its
        notice (``_end_run_honestly``), as a share whose end date passes may keep its access until they can be. Neither
        such a run nor one that Box did not give a page of the catch-up is complete, outside a platform full sync: what
        that unlinks does not depend on the dates."""
        expiries = self._expiries
        if expiries.reads:
            self.logger.info("box.expiry.reads", extra={"items": expiries.reads, "calls": expiries.read_calls})
        if expiries.past_end:
            self.logger.info("box.expiry.listed_past_end", extra={
                "items": len(expiries.past_end), "shares": sum(expiries.past_end.values()),
                "item_ids": sorted(expiries.past_end)[:10],
            })
            await self._warn_about_end_dates(
                "Box still lists shares past their end date",
                "Box still lists some shares whose end date has passed, often a group's, as Box may not end those by "
                "itself. PipesHub gives no access through them. If they were meant to end, there is nothing to do. To "
                "give the access back, set a later end date on the share in Box or remove its end date, or share the "
                "item again.",
            )
        if (expiries.faulted or self._catch_up_page_failed) and (
            self.data_entities_processor.full_sync_running(self.connector_id) is not True
        ):
            self._read_complete = False
        if expiries.faulted:
            self._run_failures.setdefault("end_dates", (
                "Some end dates of Box shares could not be read from, or saved to, PipesHub's key-value store, so a share "
                "whose end date passes may keep its access in PipesHub until they can be. Each sync tries again; if this "
                "keeps happening, check that store, then run a Full sync, which reads the end dates from Box again."))

    async def _warn_about_end_dates(self, event: str, message: str) -> None:
        """A notice whose text holds no count, so the platform's repeat backoff keeps runs that say the same to one."""
        try:
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title(event),
                message=message,
            )
        except Exception as e:
            error_class.log_failure(self.logger, "box.expiry.notice_failed", e, include_error_text=False)

    def _box_calls(self) -> int:
        """The Box calls this process has made this month (the governor's count): what a run's work cost is the
        difference."""
        return int(self.governor.snapshot()["calls"]) if self.governor is not None else 0

    async def _walk_users(
        self, users: list[AppUser], readers: set[str], checkpoint: WalkCheckpoint, *, keeps_roots: bool,
    ) -> BoxWalk:
        """Walk what the active PipesHub users who can be acted as see (``walk.BoxWalk``). ``keeps_roots``: a root finished
        is kept only by a run whose user and group reads are complete: one written while a group list was missing lost
        that group's grants, and must be walked again."""
        in_scope = await self._users_to_walk(users, readers)
        service_account_id = await self.data_source.service_account_id()
        walk = BoxWalk(
            self, in_scope, {u.source_user_id: u for u in users if u.source_user_id}, service_account_id,
            completed_roots=checkpoint.completed_roots, budget=self._walk_budget,
            on_root_done=partial(self._root_done, checkpoint) if keeps_roots else None,
            owed_arrivals=checkpoint.arrivals,
        )
        if not service_account_id:
            # Box refuses As-User with the app's own id, and that refusal reads as settled: without the id the service
            # account's own files would be taken as unreadable, so nothing is listed.
            self.logger.warning("Could not identify the Box service account; this user's files are not listed.")
            self._read_complete = False
            walk.report.stopped = True
            return walk
        self.logger.info(f"Walking what {len(in_scope)} active users see")
        await walk.run()
        walk.report_action_items()
        self._walk_covered = walk.report.walked_every_root
        self._walk_unfinished = not walk.report.finished
        if walk.report.place_unknown:
            # Items whose stored folder no listing of this run confirmed: where they are now is not known.
            self._place_unknown = True
        self.logger.info(
            "box.walk.done",
            extra={"roots": walk.report.roots, "roots_done": len(walk.report.roots_done),
                   "roots_skipped": len(walk.report.roots_skipped), "roots_failed": len(walk.report.roots_failed),
                   "stopped": walk.report.stopped, "owner_reads": walk.report.owner_reads,
                   "acl_unread": walk.report.acl_unread, "out_of_scope": walk.report.out_of_scope, "place_unknown": walk.report.place_unknown},
        )
        return walk

    async def _walk_as(self, entry: dict, seer: str) -> bool:
        """What a stored folder whose owner the app cannot act as holds, read as someone who sees it; whether all of it was read."""
        walk = BoxWalk(
            self, [self._linked_users[seer]], self._linked_users, await self.data_source.service_account_id(),
            budget=self._walk_budget,
        )
        return await walk.walk_as(entry, seer)

    async def _root_done(self, checkpoint: WalkCheckpoint, walk: BoxWalk, root_id: str) -> None:
        """A root finished, kept in the checkpoint CHECKPOINT_EVERY at a time."""
        checkpoint.completed_roots.append(root_id)
        checkpoint.refused = {folder: [owner, *seers] for folder, (owner, seers) in self._refused_listings.items()}
        checkpoint.unsaved += 1
        # Roots are kept only with the end dates their reads found: a stop walks them again.
        if checkpoint.unsaved >= CHECKPOINT_EVERY and await self._expiries.flush():
            await self._walk_state.save_checkpoint(checkpoint)

    async def _ask_for_a_full_sync_after_a_gap(self) -> None:
        """Box lost the changes since the stored position, and the walk that stood in for them has read all of Box. It
        deletes only what Box shows as trashed: what was deleted for good, or moved where the app reads nothing, answers
        a plain 404, which proves nothing, and keeps its readers until a platform full sync's unlink. So one is asked for,
        and starts when this run ends. Once for a lost position, and not again before Box answered a poll or its retention
        has passed: a Box that refuses every position it gives is not read in full over and over. A failed write fails
        the run with its walk still owed, and the next run asks."""
        if self.data_entities_processor.full_sync_running(self.connector_id) is True and self.full_sync_coverage().complete:
            return  # this run's own unlink follows
        streak, now = await self._poll_streak(), get_epoch_timestamp_in_ms()
        if now - streak["asked"] < self.BOX_EVENT_STREAM_RETENTION_DAYS * 24 * 3600 * 1000:
            return
        await self.data_entities_processor.owe_full_sync(self.connector_id)
        streak["asked"], self._streak_cleared = now, False
        await self.config_service.update_config(self._poll_streak_path(), lambda _c: streak, keep_in_cache=False)
        # Last, so a store that cannot keep the note does not start one full sync after the other. Should it not start, the
        # next sync is the full one, whoever starts that.
        await self.request_sync()
        self.logger.info("Asked for a full sync: Box no longer had the changes since the last sync, and only a full sync "
                         "removes what was deleted for good since then")

    async def _finish_walk(self, walk: BoxWalk, checkpoint: WalkCheckpoint) -> None:
        """A walk that finished, with every read complete and its sweep done, settles: the stream goes on from its
        anchor and nothing is owed. Otherwise what it finished is kept for the next run, and the walk stays owed."""
        if not await self._expiries.flush():
            # The end dates its reads found are not kept, so neither is what it finished since its last checkpoint: the
            # walk stays owed and walks those roots again.
            self._read_complete = False
            return
        retention_ms = self.BOX_EVENT_STREAM_RETENTION_DAYS * 24 * 3600 * 1000
        anchor = checkpoint.anchor
        if walk.report.finished and self._read_complete and checkpoint.swept and anchor is not None:
            if int(datetime.now(timezone.utc).timestamp() * 1000) - anchor.taken_at >= retention_ms:
                # Box no longer holds the events since the anchor: a new walk is owed.
                self.logger.warning("box.walk.anchor_expired")
                await self._walk_state.owe(OwedWalk({GAP}))
                await self._walk_state.drop_checkpoint()
                return
            if checkpoint.after_gap:
                await self._ask_for_a_full_sync_after_a_gap()
            await self._walk_state.settle(
                anchor, self._scope.key(), marks_pending=await self._narrowing_marks_pending(),
            )
            await self._walk_state.drop_checkpoint()
            await self._walk_state.note_repair_done()
            # The walk read for every user in scope: nobody's root is owed a read any more.
            await self._walk_state.save_scope(walk.in_scope_ids)
            marks = await self._walk_state.read_marks()
            if marks:
                await self._walk_state.save_marks({}, had_any=True)
            return
        if anchor is not None:
            await self._walk_state.save_checkpoint(checkpoint)
        if not self._read_complete:
            self.logger.warning(
                "⚠️ [Full Sync] Part of Box could not be read, so the event-stream position was not saved "
                "and the next run will be a full sync again."
            )
        elif not walk.report.finished:
            self.logger.info("box.walk.unfinished", extra={"roots_failed": len(walk.report.roots_failed),
                                                          "stopped": walk.report.stopped})
        if GAP in self._walk_reasons and walk.report.stopped and anchor is not None:
            # Box no longer held the changes since the stored position, and the walk that stands in for them stopped
            # at the cap: access changed in that window may not be applied until the walk completes.
            since = datetime.fromtimestamp(anchor.taken_at / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            replace_action_item(self, GAP_WALK_ITEM, ActionItem(
                code=GAP_WALK_ITEM,
                title="Box changes may not be applied yet",
                message=(f"Box no longer had the changes made before {since}, and the full read of Box that replaces "
                         "them stopped at the API budget. Sharing changed in Box around then may not be applied until "
                         "it completes."),
            ))
        elif anchor is None:
            # Taking the anchor warned already; the next run walks again.
            self.logger.info("box.walk.not_anchored")

    async def _owe_what_box_refused(self, *, accounts: Collection[str] = ()) -> bool:
        """What this run was shown and Box would not let it read, owed as marks: everything each of ``accounts`` sees (a walk
        that ends while they are refused never comes back to it), and each folder Box would not list once
        (``_refused_listings``), which would else be left out for good. Whether they are kept; if not, the run ends partial,
        and a walk stays owed."""
        listings, self._refused_listings = self._refused_listings, {}
        accounts = {*accounts, *self._places_missed}
        if not accounts and not listings:
            return True
        reconciler = EventReconciler(self)
        if await reconciler.load():
            for box_id in accounts:
                reconciler.owe_account(box_id)
            for folder_id, (owner, seers) in listings.items():
                reconciler.owe_listing(folder_id, owner, seers)
            if await reconciler.save():
                return True
        self._changes_not_kept()
        return False

    async def _narrowing_marks_pending(self) -> bool:
        """Whether a change that narrows access is still unapplied; True when that cannot be read (fail closed: a build
        rolled back to then walks)."""
        reconciler = EventReconciler(self)
        return reconciler.narrowing_pending if await reconciler.load() else True

    async def _page_share_history(
        self, reconciler: EventReconciler, reached: set[str] | None, position: str, types: tuple[str, ...],
        pages: int, keep: Callable[[str], Awaitable[bool]],
    ) -> tuple[int, str, str, int]:
        """Up to ``pages`` pages of the history of ``types`` from ``position``, as marks, each page's stored before
        ``keep`` stores the position past it. The pages left, the position reached, how it stopped ("end": no page left;
        "more": out of pages; "failed": a page or its marks could not be read or stored, or ``keep`` refused), and the
        events read."""
        total = 0
        while pages > 0:
            pages -= 1
            response = await self.data_source.events_get_events(
                stream_type='admin_logs', stream_position=position, limit=500, event_type=list(types),
            )
            if not response.success:
                self.logger.warning("box.replay.page_failed", extra={"status": response.status})
                self._mark_read_incomplete(response)
                self._catch_up_page_failed = True
                if response.status == 403:
                    self._refused_scope(
                        "share_history", response, "Manage enterprise properties",
                        "to read its sharing history again, so a share given before the update may keep its access past "
                        "its end date", fails=False,
                    )
                # Even a refusal Box settles (a 403) leaves the page unread: a later run reads it again.
                await keep(position)
                return pages, position, "failed", total
            data = self._to_dict(response.data)
            events = [e for e in data.get('entries') or [] if (e or {}).get('event_type') in types]
            next_position = data.get('next_stream_position')
            if events:
                total += len(events)
                await reconciler.read(events, live=False, reached=reached)
                if not await reconciler.save():
                    # Stay before this page: its marks are not stored.
                    self._changes_not_kept()
                    return pages, position, "failed", total
            if not next_position or next_position == position or not events:
                return pages, position, "end", total
            position = str(next_position)
            if not await keep(position):
                return pages, position, "failed", total
        return pages, position, "more", total

    def _catch_up_path(self) -> str:
        return f"/services/connectors/{self.connector_id}/{CATCH_UP_KEY}"

    async def _catch_up_share_history(self, *, covered: bool = False) -> Optional[dict]:
        """Once per connector, the first run of a version that learns end dates starts reading the share history again
        from the start (``{"position": "0"}``), end-date events first: a share given before that version has a date only
        the history names. ``covered``: this run's own replay starts from the start (a new connector, or a platform full
        sync), which reads the same types, so none is owed. Its stage and position are one KV key, created once
        (``create_config_if_absent``) and moved on by compare-and-set, so it starts once whatever stops or runs at the
        same time, and goes on where it stopped. Its state while it runs, else None. A store fault, or a key this version
        did not write, starts or reads nothing this run, and is reported (``_report_end_dates``)."""
        if self._catch_up_done:
            return None
        if self._catch_up is None:
            try:
                path = self._catch_up_path()
                state = await self.config_service.get_config(
                    path, use_cache=False, keep_in_cache=False, raise_on_error=True,
                )
                if not isinstance(state, Mapping):
                    start = {"state": "done"} if covered else {
                        "state": "running", "stage": "expiry", "position": '0', "told": False,
                    }
                    if await self.config_service.create_config_if_absent(path, start):
                        if not covered:
                            self.logger.info("box.replay.catch_up_started")
                        state = start
                    else:
                        state = await self.config_service.get_config(
                            path, use_cache=False, keep_in_cache=False, raise_on_error=True,
                        )
            except Exception as e:
                error_class.log_skipped_failure(self.logger, "box.replay.catch_up_failed", e, include_error_text=False)
                self._expiries.elsewhere_unread = True
                return None
            if not (isinstance(state, Mapping) and (
                state.get("state") == "done"
                or (state.get("state") == "running" and state.get("stage") in (*_CATCH_UP_NEXT, "read"))
            )):
                self.logger.warning("box.replay.catch_up_state_unknown")
                self._expiries.elsewhere_unread = True
                return None
            self._catch_up = dict(state)
        self._catch_up_done = self._catch_up["state"] == "done"
        return None if self._catch_up_done else self._catch_up

    async def _page_catch_up(self, reconciler: EventReconciler, reached: set[str] | None, pages: int) -> tuple[bool, int]:
        """The catch-up's pages within what the run has left, stage by stage. Whether history is left to read, and the
        events read."""
        state, total = self._catch_up or {}, 0
        while (stage := state.get("stage")) in _CATCH_UP_TYPES:
            if pages <= 0:
                return True, total

            async def keep(position: str, stage: str = stage) -> bool:
                # Only from where this run read it: another process that went on first keeps its position.
                if not await self._move_catch_up({"stage": stage, "position": state.get("position")}, {"position": position}):
                    return False
                state["position"] = position
                return True

            pages, _, stopped, read = await self._page_share_history(
                reconciler, reached, str(state.get("position") or '0'), _CATCH_UP_TYPES[stage], pages, keep,
            )
            total += read
            if stopped != "end" or not self._read_complete:
                return True, total
            following = _CATCH_UP_NEXT[stage]
            if not await self._move_catch_up({"stage": stage}, {"stage": following, "position": '0'}):
                return True, total
            state["stage"], state["position"] = following, '0'
        return False, total

    async def _move_catch_up(self, expect: Mapping[str, object], changes: Mapping[str, object]) -> bool:
        """The catch-up's key changed by compare-and-set, only while it holds ``expect``: whether this call changed it."""
        return await update_config_changed(
            self.config_service, self._catch_up_path(),
            lambda current: {**current, **changes} if isinstance(current, Mapping) and current.get("state") == "running"
            and all(current.get(k) == v for k, v in expect.items()) else NO_CHANGE,
            keep_in_cache=False,
        )

    async def _tell_catch_up(self, reconciler: EventReconciler, *, more: bool) -> None:
        """The catch-up's two notices, each sent once, by the process whose compare-and-set moved it: that it runs, with
        what is left to read, and that it is done, once the history is read and no item it named waits for its read (one
        that ends in its first run sends only the second)."""
        state = self._catch_up or {}
        left = sum(1 for m in reconciler.marks.values() if m.replay)
        try:
            if not more and not left:
                if await self._move_catch_up({"stage": "read"}, {"state": "done"}):
                    self.logger.info("box.replay.catch_up_done")
                    await self.notify(
                        type=NotificationType.CONNECTOR_INFO,
                        severity=NotificationSeverity.INFO,
                        title=self._notification_title("finished reading Box's sharing history again"),
                        message=(
                            "The connector has read the last year of Box's sharing history again, so shares given "
                            "before the update now end at their end dates in PipesHub. A share given more than a year "
                            "before the update is not in that history: a Full sync reads its end date."
                        ),
                    )
                self._catch_up_done = True
                return
            if not state.get("told") and await self._move_catch_up({"told": False}, {"told": True}):
                state["told"] = True
                await self.notify(
                    type=NotificationType.CONNECTOR_WARNING,
                    severity=NotificationSeverity.WARNING,
                    title=self._notification_title("reading Box's sharing history again"),
                    message=(
                        "PipesHub now ends a Box share at its end date. To learn the end dates of shares given before "
                        "this update, the connector reads the last year of Box's sharing history again, a little at "
                        f"each sync: {left} item(s) are left to read so far"
                        f"{', and more of the history is still to come' if more else ''}. Until it finishes, a share "
                        "that ended before the update may still give access in PipesHub. One more notice follows when "
                        "it is done."
                    ),
                )
        except Exception as e:
            error_class.log_failure(self.logger, "box.replay.catch_up_failed", e, include_error_text=False)

    async def _replay_share_history(
        self, reconciler: EventReconciler, reached: set[str] | None, *, only_if_pending: bool = False,
    ) -> None:
        """The enterprise's collaboration history (``admin_logs``, up to a year) becomes marks on the items it names, so
        a share the walk cannot find (an access-only one, which no root lists) is still read, and an end date set or
        moved is learned. Replayed events never revoke on read, and items this walk just wrote from a complete read are
        not read again. At most ``SHARE_HISTORY_PAGES`` pages a run, resumed from ``share_history_position``, whose
        ``position`` stays a plain stream position; a platform full sync's prep deletes it, so that sync replays from
        the start. Once per connector the history is also read from the start again, within the same pages
        (``_catch_up_share_history``)."""
        try:
            saved = await self.box_cursor_sync_point.read_sync_point(self.SHARE_HISTORY_KEY)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.replay.position_read_failed", e, include_error_text=False)
            self._read_complete = False
            return
        if not reconciler._loaded and not await reconciler.load():
            self._changes_not_kept()
            return
        if only_if_pending and (saved or {}).get("pending") is not True:
            return
        stream_position = (saved or {}).get("position") or '0'
        # With no walk (``reached`` None) only a replay that a walk left pending goes on; the catch-up does in any run.
        ordinary = reached is not None or (saved or {}).get("pending") is True
        # A replay from the start reads every type the catch-up would: a new connector's, or a platform full sync's.
        catch_up = await self._catch_up_share_history(covered=ordinary and stream_position == '0')
        if not ordinary and catch_up is None:
            return
        pending = not ordinary
        total = used = 0
        try:
            for _ in range(self.SHARE_HISTORY_PAGES if ordinary else 0):
                used += 1
                response = await self.data_source.events_get_events(
                    stream_type='admin_logs', stream_position=stream_position, limit=500,
                    event_type=list(SHARE_HISTORY_TYPES),
                )
                if not response.success:
                    self.logger.warning("box.replay.page_failed", extra={"status": response.status})
                    self._mark_read_incomplete(response)
                    if response.status == 403:
                        self._refused_scope(
                            "share_history", response, "Manage enterprise properties",
                            "to read its sharing history, so shares that no folder lists may be missed", fails=False,
                        )
                    # Even a refusal Box settles (a 403) leaves the page unread: a later run reads it again.
                    await self.box_cursor_sync_point.update_sync_point(
                        self.SHARE_HISTORY_KEY, {"position": stream_position, "pending": True},
                    )
                    pending = True
                    break
                data = self._to_dict(response.data)
                events = [e for e in data.get('entries') or [] if (e or {}).get('event_type') in SHARE_HISTORY_TYPES]
                next_position = data.get('next_stream_position')
                if events:
                    total += len(events)
                    await reconciler.read(events, live=False, reached=reached)
                    if not await reconciler.save():
                        # Stay before this page: its marks are not stored.
                        self._changes_not_kept()
                        break
                if not next_position or next_position == stream_position or not events:
                    break
                stream_position = str(next_position)
                await self.box_cursor_sync_point.update_sync_point(
                    self.SHARE_HISTORY_KEY, {"position": stream_position, "pending": True},
                )
            else:
                if ordinary:
                    # Ordinary runs page on from here, as incremental work, with no walk.
                    self.logger.info("box.replay.more_pages", extra={"pages": self.SHARE_HISTORY_PAGES})
                pending = True
            self._share_history_owed = ordinary and pending
            if not pending and self._read_complete:
                await self.box_cursor_sync_point.update_sync_point(
                    self.SHARE_HISTORY_KEY, {"position": stream_position, "pending": False},
                )
            more, caught_up = (
                await self._page_catch_up(reconciler, reached, self.SHARE_HISTORY_PAGES - used)
            ) if catch_up else (False, 0)
            self._share_history_owed = self._share_history_owed or more
            # Replayed reads are incremental work, within their own budget a run.
            await reconciler.apply()
            await reconciler.save()
            self.logger.info(
                "box.replay.done", extra={"events": total + caught_up, "marks_pending": len(reconciler.marks)},
            )
            if catch_up:
                await self._tell_catch_up(reconciler, more=more)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.replay.failed", e, include_error_text=False)
            self._mark_read_incomplete(e)

    @_reports_a_run_of_its_own
    async def run_incremental_sync(self) -> None:
        """
        Runs an incremental sync using the Box Enterprise Event Stream. Called on its own, its outcome is reported as
        ``run_sync``'s is; inside ``run_sync``, that run reports it.
        """
        async with self._one_sync_at_a_time(), self._governed_run(), self._reported_run():
            try:
                await self._run_incremental_sync()
            finally:
                await self._withhold_content_hidden_this_run()
                # No incremental run lists every item: it keeps what a walk earned and never earns it.
                await self._attributes.finish(complete=False)

    async def _run_incremental_sync(self) -> None:
        self.logger.info("🔄 [Incremental] Starting Box Enterprise incremental sync.")

        # Set before the user and group refresh: a batch applied without those groups loses their edges.
        self._read_complete = True
        self._start_run()
        await self._load_scope()
        await self._attributes.load()
        await self._retry_kept_removals()
        users: list[AppUser] = []
        users_complete = False
        try:
            self.logger.info("👥 [Incremental] Refreshing User list...")
            users = await self._sync_users()
            # From here on a refused sign-in keeps the stream position: the changes since it are read once Box lets
            # the app in again.
            if await self._stopped_by_refused_sign_in():
                return

            # Update the in-memory or DB map of users so we can link files to them later
            await self.data_entities_processor.on_new_app_users(users)
            users_complete = self._read_complete
            self._find_chosen_owners()

            self.logger.info("🛡️ [Incremental] Refreshing Virtual Groups...")
            await self._ensure_virtual_groups()

            self.logger.info("👥 [Incremental] Refreshing User Groups...")
            await self._sync_user_groups()
            if await self._stopped_by_refused_sign_in():
                return
            await self._write_folders_above_chosen()

        except Exception as e:
            # Without its text: a store's error can quote what it was given, emails among it.
            error_class.log_skipped_failure(self.logger, "box.incremental.refresh_failed", e, include_error_text=False)
            self._read_complete = False
        # Hiding needs only a complete user list, so it is not held back with the changes below.
        await self._withhold_hidden_content()
        await self._settle_owner_edges(full_sync=False)
        if not users_complete:
            # Without the user list no share or removal in a batch can be applied, so nothing is passed over.
            self.logger.warning(
                "❌ [Incremental] The Box user list could not be read, so no changes are applied this run and "
                "the event-stream position is kept until it can be read."
            )
            return
        # A read written with a stale group list drops the grants of groups it does not hold: marks wait for a full one.
        refresh_complete = self._read_complete

        # A full sync walks every account; here only those linked anew are read, before the events are applied.
        await self._restore_newly_linked(users)
        # And the users newly in scope, or added to a group: what their roots show that the graph does not hold.
        await self._run_seer_marks(users)
        await self._save_owner_state()
        await self._report_held(full=False)

        try:
            await self._read_event_stream(users, refresh_complete=refresh_complete)
            if self._seers_raised and not self._sign_in_refused:
                await self._run_seer_marks(users)
            if refresh_complete and not self._sign_in_refused:
                # The share history a full sync could not finish is paged on here, and the catch-up until it is done.
                await self._replay_share_history(EventReconciler(self), None, only_if_pending=self._catch_up_done)
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.incremental.failed", e, include_error_text=False)
            self._mark_read_incomplete(e)

        # The whole pass a filter change owes, when no run finished it yet: after the events, so what they moved is
        # placed where they found it. It does not hold the stream: until one completes, each run makes it again.
        if not self._sign_in_refused:
            # Under In it waits for a refused owner of a chosen folder: until they are asked, what lies in it may be stored
            # at the top, and would go.
            chosen = self._scope.folders
            waits = not chosen.exclude and not chosen.is_everything and any(
                [await self.filters_theirs(o) is not False for o in self._known_refused]
            )
            await self._remove_out_of_scope(full_pass=not waits)
            if self._candidates:
                # What it met but could not remove yet (the share history's reads, say) is read again next run.
                reconciler = EventReconciler(self)
                kept = await reconciler.load()
                if kept:
                    await self._owe_scope_reads(reconciler, set(self._candidates))
                    kept = await reconciler.save()
                if not kept:
                    self._changes_not_kept()
                self._candidates.clear()
        # What the events (and the reads they owed) met that the file type or date filter leaves out.
        await self._remove_filtered_files()
        await self._owe_what_box_refused()
        # The end dates of what the run read after its last save (a user's root walked after the events, say).
        if not await self._expiries.flush():
            self._read_complete = False

    async def _stream_position(self) -> Optional[Anchor]:
        """Where the stream goes on from: v1's position, or v2's while marks that narrow access are pending. Raises
        when the store cannot be read (an outage must not re-anchor at "now" and drop every event since)."""
        data = await self.box_cursor_sync_point.read_sync_point("event_stream_cursor")
        if data and data.get("cursor"):
            return Anchor(str(data["cursor"]), int(data.get("cursor_updated_at") or 0))
        owed = await self._walk_state.read_owed()
        if owed.position is not None and not owed.walk_reasons:
            return owed.position
        return None

    async def _read_event_stream(self, users: list[AppUser], *, refresh_complete: bool) -> None:
        """Read the stream page by page while pages return events. Each page's live revocations and deletes are applied
        as it is read; its marks are stored, then the position moves past it. Once the stream is read (or a poll fails),
        every pending mark is applied once, narrowing ones first, so a mark costs one read a run however many pages
        there are. A page whose marks cannot be stored is not passed. A stale group list (``refresh_complete`` false)
        applies no mark but deletes and revocations: a read written without a group drops that group's grant."""
        # Until its end is reached below: every return before that leaves changes to the next run.
        self._stream_unread = True
        polled = True
        try:
            position = await self._stream_position()
        except Exception as e:
            error_class.log_skipped_failure(self.logger, "box.incremental.position_read_failed", e, include_error_text=False)
            self._changes_not_kept()
            return
        reconciler = EventReconciler(self)
        if not await reconciler.load():
            self._changes_not_kept()
            return
        stream_position = position.cursor if position is not None else 'now'
        updated_at = position.taken_at if position is not None else None
        await self._owe_due_expiries(reconciler, read_first=refresh_complete)
        if not await self._remove_met_on_the_event_path(reconciler):
            return
        for _ in range(self.MAX_EVENT_PAGES):
            if await self._stopped_by_refused_sign_in():
                return
            response = await self.data_source.events_get_events(
                stream_position=stream_position,
                stream_type='admin_logs_streaming',
                limit=500,
                event_type=sorted(BOX_EVENTS_ACTED_ON),
            )
            if not response.success:
                if self._is_sign_in_refusal(response):
                    self._sign_in_refused = True
                    await self._stopped_by_refused_sign_in()
                    return
                if self._stream_position_rejected(response):
                    self.logger.warning("box.incremental.stream_gap", extra={"status": response.status})
                    self._stream_gap = True
                    return
                self.logger.warning("box.incremental.poll_failed", extra={"status": response.status})
                if response.status == 403:
                    self._refused_scope("events", response, "Manage enterprise properties", _EVENTS_REFUSED, fails=True)
                elif response.status in _SETTLED_POLL_ANSWERS and await self._count_poll_refusal():
                    # Box keeps refusing the position: what changed since it cannot be read, so one walk reads it.
                    self.logger.warning("box.incremental.poll_refused_again", extra={"status": response.status})
                    self._stream_gap = True
                    return
                else:
                    self._failed_read("events", response, "Box's event stream could not be read, so changes made in "
                                      "Box since the last sync were not applied")
                polled = False
                break
            await self._poll_answered()
            data = self._to_dict(response.data)
            events = data.get('entries') or []
            next_position = data.get('next_stream_position')
            acted_on = self._acted_on(events)
            if acted_on:
                await reconciler.read(acted_on, live=True)
                if not await reconciler.save():
                    self._changes_not_kept()
                    return
            if await self._stopped_by_refused_sign_in():
                return
            if next_position and str(next_position) != stream_position:
                stream_position = str(next_position)
                updated_at = int(datetime.now(timezone.utc).timestamp() * 1000)
            if not await self._remove_met_on_the_event_path(reconciler):
                return
            if updated_at is not None and not refresh_complete:
                # No mark is applied this run: the position moves past each page once its marks are stored.
                await self._save_stream_position(Anchor(stream_position, updated_at), reconciler)
            if not events:
                break
        else:
            polled = False  # as many pages as one run reads, and the last still held changes
        if refresh_complete and not self._sign_in_refused:
            if reconciler.marks:
                owed_stored = True
                if grantees := reconciler.new_grantees():
                    owed_stored = await self.raise_seer_marks(grantees, "shared_with")
                    await self._run_seer_marks(users)
                await reconciler.apply()
                if not await reconciler.save():
                    self._changes_not_kept()
                    return
                # A grantee's root read the store refused would be lost once the position moves past its event: the
                # marks still apply (removals are not held up), and the next run reads the same changes again.
                if not owed_stored:
                    self._changes_not_kept()
                    return
            # The position moves once what the marks met out of scope is removed (or owed a read): a removal that
            # fails part way keeps it, and the next run reads the same changes again.
            if not await self._remove_met_on_the_event_path(reconciler):
                return
            if updated_at is not None:
                await self._save_stream_position(Anchor(stream_position, updated_at), reconciler)
            if await self._stopped_by_refused_sign_in():
                return
        self._stream_unread = not polled
        reconciler.report()
        self.logger.info(
            "box.incremental.done",
            extra={"marks_pending": len(reconciler.marks), "revoked_on_read": reconciler.revoked,
                   "events_unparsable": sum(reconciler.unparsable.values())},
        )

    async def _save_stream_position(self, anchor: Anchor, reconciler: EventReconciler) -> None:
        await self._walk_state.save_position(
            anchor, held_attempts=0, marks_pending=reconciler.narrowing_pending,
            # An incremental run reads under the filters the last walk read under: others owe a walk. That is how a full walk
            # is owed here (``_walk_again``): saved as none, they have changed for the next run.
            scope_key="" if self._walk_again else self._scope.key(),
        )

    async def _read_events_since_anchor(self, reconciler: EventReconciler, anchor: Anchor) -> None:
        """While a walk is owed, the changes since its anchor are read too: removals and deletes are applied as they
        are read, and their marks stored, so no unrelated fault that keeps the walk unfinished holds a revocation back.
        The position does not move: the stream goes on from the anchor once the walk settles."""
        position = anchor.cursor
        for _ in range(self.MAX_EVENT_PAGES):
            if self._sign_in_refused:
                return
            response = await self.data_source.events_get_events(
                stream_position=position, stream_type='admin_logs_streaming', limit=500,
                event_type=sorted(BOX_EVENTS_ACTED_ON),
            )
            if not response.success:
                if self._is_sign_in_refusal(response):
                    self._sign_in_refused = True
                elif response.status == 403:
                    self._refused_scope("events", response, "Manage enterprise properties", _EVENTS_REFUSED, fails=True)
                self.logger.warning("box.walk_owed.poll_failed", extra={"status": response.status})
                return
            data = self._to_dict(response.data)
            events = data.get('entries') or []
            acted_on = self._acted_on(events)
            if acted_on:
                await reconciler.read(acted_on, live=True, repeats=True)
                if not await reconciler.save():
                    return
            next_position = data.get('next_stream_position')
            if not events or not next_position or str(next_position) == position:
                return
            position = str(next_position)

    def _stream_position_rejected(self, response: BoxResponse) -> bool:
        """Box refusing the stored position (too old, or unknown): the changes since it cannot be read."""
        if response.status not in (400, 404, 410):
            return False
        return "stream_position" in f"{response.error or ''} {response.message or ''} {response.code or ''}".lower()

    def _acted_on(self, events: list[dict]) -> list[dict]:
        """Box may send a type the request's filter left out; each event is sorted once, acted on or counted."""
        acted_on: list[dict] = []
        skipped: Counter[str] = Counter()
        for event in events:
            event_type = (event or {}).get('event_type') if isinstance(event, dict) else getattr(event, 'event_type', None)
            if event_type in BOX_EVENTS_ACTED_ON:
                acted_on.append(event)
            else:
                skipped[str(event_type)] += 1
        for event_type, count in sorted(skipped.items()):
            self.logger.debug(
                "Skipped Box events that change nothing PipesHub keeps",
                extra={"event_type": event_type, "events_skipped": count},
            )
        return acted_on

    async def _fetch_and_sync_items_as_shared_with_me(
        self,
        # (item_id, item_type, collaborator_box_id, collaborator_email, owner_email)
        items: List[Tuple[str, str, str, str, Optional[str]]],
    ) -> None:
        """
        For collaboration-grant events: fetch each item as the collaborator and upsert with
        is_shared_with_me=True so the record is linked to their Shared with Me group.

        Skips items owned by a user outside our org: Box's Files/Folders API reliably 404s
        even for the legitimate collaborator (impersonated via As-User) when the owner is
        external, so attempting the fetch is guaranteed-wasted work that only produces noisy
        warnings. Owners are resolved in one batched `_get_app_users_by_emails` call (not
        per-item) to avoid an N+1 lookup. Items with no resolvable owner_email are still
        attempted, since we can't confirm they're external.
        """
        if not items:
            return

        owner_emails = {owner_email for _, _, _, _, owner_email in items if owner_email}
        in_org_owner_emails = set()
        if owner_emails:
            owner_users = await self._get_app_users_by_emails(list(owner_emails))
            in_org_owner_emails = {u.email for u in owner_users}

        # Group by collaborator: one view of Box per collaborator
        by_collaborator: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}  # (box_id, email) -> [(item_id, item_type)]
        for item_id, item_type, collab_box_id, collab_email, owner_email in items:
            if owner_email and owner_email not in in_org_owner_emails:
                self.logger.debug(
                    "Not adding a Box item to Shared with Me: its owner is outside this org", extra={"item_id": item_id}
                )
                continue
            if self._skip_account(collab_box_id, 1):
                continue
            key = (collab_box_id, collab_email)
            if key not in by_collaborator:
                by_collaborator[key] = []
            by_collaborator[key].append((item_id, item_type))

        for (collab_box_id, collab_email), collab_items in by_collaborator.items():
            try:
                ds = self.data_source.for_user(collab_box_id)
                updates_to_push = []
                for item_id, item_type in collab_items:
                    try:
                        if (item_type or "").lower() == "folder":
                            folder_response = await ds.folders_get_folder_by_id(item_id, fields=ITEM_FIELDS)
                            if not folder_response.success:
                                self.logger.warning(f"Failed to fetch folder {item_id} as shared-with-me: {folder_response.error}")
                                await self._note_failed_read_as(collab_box_id, folder_response)
                                continue
                            entry = self._to_dict(folder_response.data)
                        else:
                            file_response = await ds.files_get_file_by_id(item_id, fields=item_fields())
                            if not file_response.success:
                                self.logger.warning(f"Failed to fetch file {item_id} as shared-with-me: {file_response.error}")
                                await self._note_failed_read_as(collab_box_id, file_response)
                                continue
                            entry = self._to_dict(file_response.data)
                        if not entry:
                            continue
                        # A collaborator's path stops at what is shared with it: the owner's view places the item.
                        place = await self._owner_view(entry) if not self._scope.folders.is_everything else None
                        update_obj = await self._process_box_entry(
                            entry=entry,
                            user_id=collab_box_id,
                            user_email=collab_email,
                            record_group_id=collab_box_id,
                            ds=ds,
                            place=place,
                        )
                        if update_obj:
                            # A shared folder's contents inherit from it: only the folder joins "Shared with Me".
                            updates_to_push.append((update_obj.record, update_obj.new_permissions or []))
                    except Exception as e:
                        # Without its text: a store's or the SDK's error can quote what it was given, emails among it.
                        error_class.log_failure(
                            self.logger, "box.shared_with_me.item_failed", e, level=logging.WARNING,
                            include_error_text=False, item_id=item_id, source_user_id=collab_box_id,
                        )
                        self._mark_read_incomplete(e)
                if updates_to_push:
                    await self.data_entities_processor.on_new_records(updates_to_push)
            except Exception as e:
                error_class.log_skipped_failure(
                    self.logger, "box.shared_with_me.failed", e, include_error_text=False, source_user_id=collab_box_id
                )
                self._mark_read_incomplete(e)

    async def _owner_left_out(self, owner_id: str, item_ids: List[str]) -> bool:
        """Whether the owner filter leaves this owner's content out and removes it, known before any read: those items
        are not read, and the stored ones are noted for the removal helper. While the filter is held, every owner's
        changes are read, so a stored record it would leave out is kept up to date (``_in_scope``). Only an owner whose
        login this run knows is settled here, since the filter may name the login."""
        if self._scope.owners.is_everything or not self._box_logins.get(str(owner_id)):
            return False
        owned_by = {"id": str(owner_id), "login": self._box_logins[str(owner_id)]}
        check = self._scope.check(owned_by, None)
        if check.outcome is not ScopeOutcome.SKIP or not check.removable:
            return False
        for item_id in item_ids:
            await self._left_scope({"id": item_id, "owned_by": owned_by}, check)
        return True

    async def _owner_view(self, entry: dict) -> Ancestry | None:
        """Where an item read by someone else sits in its owner's tree: as this run already read it, else one read as
        its owner. None when the owner cannot be acted as, or the read failed."""
        item_id = str(entry.get('id') or '')
        seen_place, _ = self._seen.get(item_id, (None, None))
        if seen_place is not None:
            return seen_place
        owner = str((entry.get('owned_by') or {}).get('id') or '')
        if not owner or not self._may_act_as(owner) or (item_id, owner) in self._owner_view_failed:
            return None
        # Made once a run: a failed read is not made again.
        self._owner_view_failed.add((item_id, owner))
        view = self.data_source.for_user(owner)
        if entry.get('type') == 'folder':
            response = await view.folders_get_folder_by_id(item_id, fields=ITEM_FIELDS)
        else:
            response = await view.files_get_file_by_id(item_id, fields=ITEM_FIELDS)
        if not response.success:
            if response.about_caller or not self._refused_as_user(response):
                self._mark_read_incomplete(response)
            return None
        got = self._to_dict(response.data)
        if str((got.get('owned_by') or {}).get('id') or '') != owner:
            return None
        self._owner_view_failed.discard((item_id, owner))
        place = owner_view_place(got)
        self._seen[item_id] = (place, got.get('owned_by'))
        return place

    async def _place_in_its_folder(self, entry: dict) -> Ancestry | None:
        """Where a new item lies whose owner the app cannot ask: under the folders that who read it sees, and those
        stored above the first of them that is stored. Of who left or is outside the company that is all there is, as in
        a walk (``BoxWalk._kept_place``); who is refused for now may know more."""
        owner, seen = str((entry.get('owned_by') or {}).get('id') or ''), owner_view_place(entry)
        if self._can_read_as(owner) or await self._stored(str(entry.get('id') or '')):
            return None
        for folder_id in seen.parents:
            folder = await self.data_entities_processor.get_record_by_external_id(self.connector_id, folder_id)
            if folder is not None and not folder.is_deleted:
                above, _ = await self._stored_above(folder_id)
                parents = tuple(dict.fromkeys((*seen.parents, *above)))
                # What is stored there is kept by Not in. Under In a chosen folder may be above what is stored: only one
                # among these settles it.
                return replace(seen, parents=parents, complete=self._scope.folders.exclude)
        return replace(seen, complete=False)

    def _skip_account(self, box_user_id: str, count: int) -> bool:
        """Whether items are not read as this account this run. One Box shows unable to sign in answers As-User with a
        401: that is Box's settled answer, not a gap (a hidden owner's content is withheld, and a kept one's is read
        again by its collaborators' walks at the next full sync). One refused for a reason its status did not give is
        a gap, so the read is incomplete and the batch is read again."""
        if self._may_act_as(str(box_user_id)):
            return False
        if str(box_user_id) in self._refused_ids:
            self._read_complete = False
        self.logger.debug(
            "Not reading changed items as a Box account that cannot be acted as this run",
            extra={"source_user_id": str(box_user_id), "items": count},
        )
        return True

    async def _fetch_and_sync_files_for_owner(self, owner_id: str, file_ids: List[str]) -> None:
        """
        Reads as the owner, fetches full file details in parallel, and upserts.
        Ensures parent folders exist before processing files.
        """
        if self._skip_account(owner_id, len(file_ids)) or await self._owner_left_out(owner_id, file_ids):
            return
        try:
            # 1. Every read below acts as the file owner
            ds = self.data_source.for_user(owner_id)

            # 2. Parallel Fetch of File Details
            tasks = [ds.files_get_file_by_id(fid, fields=item_fields()) for fid in file_ids]
            responses = await asyncio.gather(*tasks, return_exceptions=True)

            # Convert each response to a dict once and reuse it for logging + both passes below.
            file_entries: List[Optional[Dict]] = []
            for file_id, res in zip(file_ids, responses):
                entry = None if isinstance(res, Exception) or not res.success else self._to_dict(res.data)
                if entry is None:
                    failure = res if isinstance(res, Exception) else res.error
                    self.logger.warning(f"Failed to fetch file {file_id} for owner {owner_id}: {failure}")
                    self._mark_read_incomplete(res)
                elif not await self._in_scope(entry, owner_id, None, owner_view=True):
                    # Not written, and its folders are not made for it.
                    entry = None
                file_entries.append(entry)
            await self._write_owner_entries(owner_id, file_entries, ds=ds)
        except Exception as e:
            # Without its text: a store's error can quote what it was given, emails among it.
            error_class.log_skipped_failure(
                self.logger, "box.owner_files.sync_failed", e, include_error_text=False,
                source_user_id=owner_id, items=len(file_ids),
            )
            self._mark_read_incomplete(e)

    async def _write_owner_entries(self, owner_id: str, file_entries: list[dict | None], *, ds: BoxDataSource) -> None:
        """Write files read as their owner, with their collaborators read as ``ds``, their parent folders first."""
        try:
            updates_to_push = []
            parent_folders_to_ensure = set()

            # First pass: collect all parent folders that need to exist
            for file_entry in file_entries:
                if not file_entry:
                    continue

                # Check if file has a parent folder
                path_collection = file_entry.get('path_collection', {}).get('entries', [])
                if path_collection:
                    parent_folder = path_collection[-1]
                    parent_id = parent_folder.get('id')
                    if parent_id and parent_id != '0':
                        parent_folders_to_ensure.add(parent_id)

            # 3. Ensure parent folders exist in database
            if parent_folders_to_ensure:
                await self._ensure_parent_folders_exist(owner_id, list(parent_folders_to_ensure), ds=ds)

            # 4. Process files (parent folders now exist)
            for file_entry in file_entries:
                if not file_entry:
                    continue

                # 5. Reuse existing _process_box_entry logic
                update_obj = await self._process_box_entry(
                    entry=file_entry,
                    user_id=owner_id,
                    user_email="incremental_sync_user",
                    record_group_id=owner_id,
                    ds=ds,
                )

                if update_obj:
                    updates_to_push.append((update_obj.record, update_obj.new_permissions))

            # 6. Batch Upsert to Database
            if updates_to_push:
                await self.data_entities_processor.on_new_records(updates_to_push)

        except Exception as e:
            # Without its text: a store's error can quote what it was given, emails among it.
            error_class.log_skipped_failure(
                self.logger, "box.owner_files.sync_failed", e, include_error_text=False,
                source_user_id=owner_id, items=len(file_entries),
            )
            self._mark_read_incomplete(e)

    async def _ensure_parent_folders_exist(self, owner_id: str, folder_ids: List[str], *, ds: BoxDataSource) -> None:
        """
        Ensures parent folders exist in the database before processing files, reading them as ``ds``.
        Recursively creates folder hierarchy if needed.
        """
        for folder_id in folder_ids:
            try:
                # Check if folder already exists in DB
                existing_folder = await self.data_entities_processor.get_record_by_external_id(
                    external_record_id=folder_id,
                    connector_id=self.connector_id
                )

                if existing_folder:
                    continue  # Folder already exists, skip

                # Fetch folder from Box and create it
                self.logger.debug(f"📁 Parent folder {folder_id} not found in DB, fetching and creating...")
                folder_response = await ds.folders_get_folder_by_id(folder_id, fields=ITEM_FIELDS)

                if not folder_response.success:
                    self.logger.warning(f"Failed to fetch parent folder {folder_id}: {folder_response.error}")
                    self._mark_read_incomplete(folder_response)
                    continue

                folder_entry = self._to_dict(folder_response.data)
                if not folder_entry:
                    continue

                # Check if this folder has parents that need to be created first (recursive)
                path_collection = folder_entry.get('path_collection', {}).get('entries', [])
                if path_collection:
                    grandparent_ids = [p.get('id') for p in path_collection if p.get('id') and p.get('id') != '0']
                    if grandparent_ids:
                        # Recursively ensure grandparents exist first
                        await self._ensure_parent_folders_exist(owner_id, grandparent_ids, ds=ds)

                # Now create the folder record
                update_obj = await self._process_box_entry(
                    entry=folder_entry,
                    user_id=owner_id,
                    user_email="incremental_sync_user",
                    record_group_id=owner_id,
                    ds=ds,
                )

                if update_obj:
                    # Create folder record immediately (not batched)
                    await self.data_entities_processor.on_new_records([(update_obj.record, update_obj.new_permissions)])
                    self.logger.debug(f"✅ Created parent folder {folder_id} in database")

            except Exception as e:
                log_skipped_part(self.logger, e, f"Error ensuring parent folder {folder_id} exists: {e}")
                self._mark_read_incomplete(e)

    async def _fetch_and_sync_folders_for_owner(self, owner_id: str, folder_ids: list[str], *, path: dict | None = None) -> None:
        """
        Reads as the owner, fetches folder details, syncs folder record,
        and recursively syncs folder contents (like full sync). ``path``: the folders above, where who reads does not see them.
        """
        if self._skip_account(owner_id, len(folder_ids)) or await self._owner_left_out(owner_id, folder_ids):
            return
        try:
            # 1. Every read below acts as the folder owner
            ds = self.data_source.for_user(owner_id)

            batch_records = []

            for folder_id in folder_ids:
                try:
                    # 2. Fetch folder metadata from Box
                    folder_response = await ds.folders_get_folder_by_id(folder_id, fields=ITEM_FIELDS)

                    if not folder_response.success:
                        self.logger.warning(f"Failed to fetch folder {folder_id}: {folder_response.error}")
                        self._mark_read_incomplete(folder_response)
                        continue

                    folder_entry = self._to_dict(folder_response.data)

                    if not folder_entry:
                        self.logger.warning(f"Converted folder entry {folder_id} is empty")
                        continue
                    if path is not None:
                        folder_entry['path_collection'] = path
                    # Out of scope: neither it nor anything in it is listed or written.
                    if not await self._in_scope(folder_entry, owner_id, None, owner_view=True):
                        continue
                    # Where the check found it: what is in it is placed below it (None: not known).
                    place = None if self._scope.folders.is_everything else self._seen.get(folder_id, (None, None))[0]

                    # 3. Process the folder itself as a record
                    update_obj = await self._process_box_entry(
                        entry=folder_entry,
                        user_id=owner_id,
                        user_email="incremental_sync_user",
                        record_group_id=owner_id,
                        ds=ds,
                    )

                    if update_obj:
                        batch_records.append((update_obj.record, update_obj.new_permissions))

                    # 4. Recursively sync folder contents (all items inside)
                    await self._sync_folder_contents_recursively(
                        owner_id=owner_id,
                        folder_id=folder_id,
                        batch_records=batch_records,
                        ds=ds,
                        above=place,
                    )

                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error processing folder {folder_id}: {e}")
                    self._mark_read_incomplete(e)

            # 5. Commit any remaining records
            if batch_records:
                self.logger.debug(f"Processing batch of {len(batch_records)} records from folder sync")
                await self.data_entities_processor.on_new_records(batch_records)

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error syncing folders for owner {owner_id}: {e}")
            self._mark_read_incomplete(e)

    async def _sync_folder_contents_recursively(
        self,
        owner_id: str,
        folder_id: str,
        batch_records: List,
        user_email: Optional[str] = None,
        *,
        ds: BoxDataSource,
        above: Ancestry | None = None,
    ) -> None:
        """
        Every item under a folder, as ``ds``, each placed in the folder it is listed in, paged by marker.
        Used by incremental sync to handle new folders.
        When user_email is provided (e.g. for shared-with-me sync), use it for Shared with Me group linking.
        ``above``: the folder's own place, under a folder filter; what the filters leave out is neither read nor
        written, nor listed.
        """
        fields = item_fields()
        effective_email = user_email or "incremental_sync_user"
        marker: str | None = None
        seen_markers: set[str] = set()
        sub_folders_to_traverse: list[tuple[str, Ancestry | None]] = []

        while True:
            try:
                response = await ds.folders_get_folder_items(
                    folder_id=folder_id,
                    limit=1000,
                    fields=fields,
                    usemarker=True,
                    marker=marker,
                )

                if not response.success:
                    self.logger.warning(f"Failed to fetch items for folder {folder_id}: {response.error}")
                    self._mark_read_incomplete(response)
                    # Even when Box settled it: what the folder holds was not read, and nothing else would ask again.
                    self._read_complete = False
                    break

                data = self._to_dict(response.data)
                for item in data.get('entries') or []:
                    try:
                        place = None
                        if above is not None:
                            own = str(item.get('id') or '') if item.get('type') == 'folder' else None
                            place = Ancestry(own, (folder_id, *above.parents), above.complete)
                        if not await self._in_scope(item, owner_id, place):
                            continue
                        update_obj = await self._process_box_entry(
                            entry=item,
                            user_id=owner_id,
                            user_email=effective_email,
                            record_group_id=owner_id,
                            ds=ds,
                            listing=Listing(folder_id, None, await self._read_entry_acl(item, ds=ds), place),
                        )

                        if update_obj:
                            batch_records.append((update_obj.record, update_obj.new_permissions))

                            # If it's a folder, mark it for recursive traversal
                            if update_obj.record.mime_type == MimeTypes.FOLDER.value:
                                sub_folders_to_traverse.append((update_obj.record.external_record_id, place))

                        # Process batch if it gets too large
                        if len(batch_records) >= self.batch_size:
                            self.logger.debug(f"Processing batch of {len(batch_records)} records")
                            await self.data_entities_processor.on_new_records(batch_records)
                            batch_records.clear()
                            await asyncio.sleep(0.1)

                    except Exception as e:
                        log_skipped_part(self.logger, e, f"Error processing item in folder {folder_id}: {e}")
                        self._mark_read_incomplete(e)

                marker = data.get('next_marker') or None
                if marker is None:
                    break
                if marker in seen_markers:
                    self.logger.warning("box.folder_listing.marker_repeated", extra={"folder_id": folder_id})
                    self._read_complete = False
                    break
                seen_markers.add(marker)

            except Exception as e:
                log_skipped_part(self.logger, e, f"Error in _sync_folder_contents_recursively for folder {folder_id}: {e}")
                self._mark_read_incomplete(e)
                break

        # Descend once the folder's last page is in: its own records are written first.
        for sub_folder_id, sub_place in sub_folders_to_traverse:
            await self._sync_folder_contents_recursively(
                owner_id, sub_folder_id, batch_records, user_email=user_email, ds=ds, above=sub_place,
            )

    async def _execute_deletions(self, file_ids: List[str]) -> None:
        """
        Remove the records of items moved to trash or deleted in Box.
        Trash counts as deleted: Box hides trashed items from everyone, and restoring
        one sends an event that syncs it again. A folder takes its contents with it.
        """
        for external_id in file_ids:
            try:
                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, external_id
                )
                if existing_record and existing_record.mime_type != MimeTypes.FOLDER.value:
                    await self.data_entities_processor.on_record_deleted(record_id=existing_record.id)
                    self.logger.debug("🗑️ Removed a Box file deleted or moved to trash in Box", extra={"item_id": external_id})
                    continue
                if existing_record:
                    root_ids = [existing_record.id]
                else:
                    # A cascade can commit partway, removing the folder but not all it held; clear what's left.
                    children = await self.data_entities_processor.get_records_by_parent(
                        connector_id=self.connector_id, parent_external_record_id=external_id
                    )
                    root_ids = [child.id for child in children or []]
                if not root_ids:
                    continue
                result = await self.data_entities_processor.on_records_deleted_cascade(
                    root_ids, self.connector_id, include_trashed_roots=True
                )
                # The graph reports a failed cascade in the result ({success: False, reason}) rather than raising.
                if not result or not result.get("success") or result.get("failed_count"):
                    self.logger.warning(
                        f"❌ Could not remove deleted Box folder {external_id} and everything in it: "
                        f"{(result or {}).get('reason') or result}; it will be retried on the next sync."
                    )
                    self._read_complete = False
                    continue
                self.logger.debug(f"🗑️ Removed Box folder {external_id} and its contents, deleted or moved to trash in Box")
            except Exception as e:
                log_skipped_part(self.logger, e, f"❌ Failed to remove deleted Box item {external_id}: {e}")
                self._mark_read_incomplete(e)

    async def _file_readers(self, record: Record) -> AsyncIterator[Optional[str]]:
        """Whom to fetch a file as, one after the other until Box gives it. First its owner, whose drive is the
        record's group, or without one the app's own account. When the app may not act as the owner (their account is
        switched off and its content kept available, say), or does not see the file itself (another company's), those
        the graph gives it to, at most OTHER_READERS: the people with a grant on it or on a folder above it, then the
        members of the groups granted there."""
        owner = None if record.external_record_group_id in ("", NO_DRIVE) else record.external_record_group_id
        yield owner
        processor, asked = self.data_entities_processor, {owner}
        for user in await processor.get_users_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True,
        ):
            account = await processor.get_app_user_by_email(user.email, self.connector_id) if user.email else None
            if account and account.source_user_id and account.source_user_id not in asked:
                asked.add(account.source_user_id)
                yield account.source_user_id
                if len(asked) > OTHER_READERS:
                    return
        for group in await processor.get_groups_with_access_to_record(record):
            for member in await self._members_to_ask(group.source_user_group_id):
                if member not in asked:
                    asked.add(member)
                    yield member
                    if len(asked) > OTHER_READERS:
                        return

    async def _members_to_ask(self, group_id: str) -> list[str]:
        """Members of a group a file may be fetched as: by the last sync's list, or, in a process that has made none,
        by one page of Box's. When Box cannot say now, nothing is settled about the file: it is asked for again later."""
        if group_id in self._group_members:
            return self._group_members[group_id]
        response = await self.data_source.groups_get_group_memberships(group_id, limit=2 * OTHER_READERS)
        if response.code == BudgetExhausted.code:
            raise BudgetExhausted()
        if not response.success and response.status not in (403, 404):
            raise map_source_status(response.status or 503, connector=self.display_name)
        entries = self._to_dict(response.data).get('entries') or [] if response.success else []
        return [str(user['id']) for entry in entries if (user := entry.get('user') or {}).get('id')]

    @staticmethod
    def _another_may_open(record: Record, reader: Optional[str], error: Exception) -> bool:
        """Whether somebody else may be given a file this account was refused: the app may not act as it now, or, of
        who is not the owner, it does not see the file or may not download it (a previewer, say). An owner's own answer
        about the file counts, and so does a refusal of the app itself or an outage."""
        info = getattr(error, "response_info", None)
        code = str(getattr(info, "code", None) or "").lower()
        if isinstance(error, IdentityUnusable) or code in CALLER_REFUSALS:
            return code not in _APP_REFUSALS
        is_owner = reader is not None and reader == record.external_record_group_id
        return not is_owner and getattr(info, "status_code", None) in (403, 404)

    async def get_signed_url(self, record: Record) -> Optional[str]:
        """
        Get a download URL for indexing (creates temporary shared link if needed).
        Uses Box's official downloads.get_download_file_url() API which:
        - Creates a temporary shared link visible in Box UI (expires in ~24 hours)
        - Returns existing shared link URL if file already has one
        - Does not require authentication headers for download
        Note: Similar to Dropbox's get_temporary_link approach. The created shared
        links expire automatically and are visible in Box UI with expiration badge.
        """
        if not self.data_source:
            raise connector_not_ready(self.display_name)

        try:
            # Get download URL (creates temporary shared link if needed, expires ~24 hours). Indexing's fetch is bulk
            # work the cap bounds; a person's preview is not. Who may open the file in PipesHub was decided before this;
            # here it is only whom Box is asked as.
            response, acted_as, first = None, False, None
            with call_class(CallClass.BULK_INDEX if is_streaming_for_indexing() else CallClass.INTERACTIVE):
                async for reader in self._file_readers(record):
                    try:
                        response = await self.data_source.for_user(reader).downloads_get_download_file_url(
                            file_id=record.external_record_id
                        )
                        break
                    except Exception as e:
                        if not self._another_may_open(record, reader, e):
                            raise
                        acted_as = acted_as or not isinstance(e, IdentityUnusable)
                        first = first or e
            if response is None:
                if not acted_as:
                    # The app could act as nobody: Box may refuse its own sign-in instead.
                    app = await self.data_source.get_current_user()
                    raise_for_stream_fetch(
                        success=app.success, has_payload=True, connector=self.display_name, status=app.status,
                        message=app.error,
                    )
                # 409, as until now, for an owner Box refused: that may pass, and a new token Box drops reads the same.
                status = 401 if isinstance(first, IdentityUnusable) else 403
                raise map_source_status(status, connector=self.display_name, reason=_NOBODY_TO_FETCH_AS)

            # Box API failures arrive as BoxAPIError and are mapped below; the
            # wrapper only reports success=False when the SDK never made the call.
            if not response.success:
                self.logger.warning(
                    f"Failed to get download URL for {record.record_name}: {response.error}"
                )
            raise_for_stream_fetch(
                success=response.success,
                has_payload=bool(response.data),
                connector=self.display_name,
                message=response.error,
            )
            # Response.data is the download URL (shared link or existing link)
            return str(response.data)

        except HTTPException:
            raise
        except GovernorRefusal as e:
            # Not sent to Box. At the cap, indexing's own deferral waits an hour and asks again; the record stays queued.
            wait = BULK_CAP_RETRY_AFTER if isinstance(e, BudgetExhausted) else max(1, int(e.retry_after or 1))
            self.logger.info("box.stream.held", extra={"record_id": record.id, "reason": e.code, "retry_after": wait})
            raise map_source_status(429, connector=self.display_name, retry_after=str(wait)) from e
        except Exception as e:
            self.logger.error(
                f"Error getting temporary download URL for record {record.id}: {e}",
                exc_info=True
            )
            # Propagate the real reason: collapsing this into None made an
            # expired token indistinguishable from a deleted file.
            raise to_stream_error(e, connector=self.display_name) from e

    async def stream_record(self, record: Record) -> StreamingResponse:
        """Stream a Box file."""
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
        """Test Box connection."""
        if not self.data_source:
            return False
        try:
            response = await self.data_source.get_current_user()
            if not response.success:
                # BoxResponse keeps Box's status: raised, so an outage escapes below and anything else answers False.
                raise ApiCallError(
                    response.error or "Box refused the connection test",
                    status_code=response.status,
                    retry_after_seconds=response.retry_after,
                )
            self.logger.info("Box connection test successful.")
            return True
        except Exception as e:
            if is_source_outage(e):
                raise
            self.logger.error(f"Box connection test failed: {e}", exc_info=True)
            return False

    def handle_webhook_notification(self, notification: Dict) -> None:
        """Ask for a sync; one asked for while another runs is re-issued after it."""
        self.logger.info("Box webhook received. Requesting a sync.")
        self.request_sync()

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
    ) -> "BoxConnector":
        """Factory method to create a Box connector instance."""
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id=connector_id,
            scope=scope,
            created_by=created_by,
        )

    async def cleanup(self) -> None:
        """Clean up Box connector resources: the HTTP connections and the Box thread pool."""
        self.logger.info("Cleaning up Box connector resources.")
        if self.governor is not None:
            try:
                await self.governor.flush()
            except Exception as e:
                error_class.log_failure(self.logger, "box.governor.flush_failed", e, include_error_text=False)
        data_source, self.data_source = self.data_source, None
        if data_source is not None:
            data_source.close()
        executor, self._executor = self._executor, None
        if executor is not None:
            # A call already running ends on its own; queued ones are dropped, so a late caller fails at once.
            executor.shutdown(wait=False, cancel_futures=True)

    async def reindex_records(self, records: List[Record]) -> None:
        """
        Reindex a list of Box records.
        """
        try:
            if not records:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(records)} Box records")
            # Read now and strictly: this instance's own may be stale, or empty in a process that never synced. What
            # the filters leave out by a fresh read is not published; the change's event removes it.
            saved_sync, _ = await read_saved_filters(self.config_service, self.connector_id, self.logger)
            scope = BoxScope.from_filters(saved_sync)
            if not scope.owners.exclude and scope.owners.missing:
                scope = scope.found_owner_keys((await self._walk_state.read_owner_scope(scope.owners.key())).found)

            updated_records_batch = []
            non_updated_records_batch = []

            # 1. Group records by Owner
            records_by_owner: Dict[str, List[Record]] = {}
            for record in records:
                owner_id = record.external_record_group_id or self.current_user_id
                if owner_id and owner_id != NO_DRIVE:
                    records_by_owner.setdefault(owner_id, []).append(record)
                else:
                    # No owner to ask: indexed again as it is stored, fetched as somebody who may open it.
                    non_updated_records_batch.append(record)

            # 2. Process per Owner, in chunks the governor admits (a reindex is bulk work, which the cap bounds)
            held_by_cap = 0
            for owner_id, owner_records in records_by_owner.items():
                try:
                    ds = self.data_source.for_user(owner_id)

                    responses: list[object] = []
                    with call_class(CallClass.BULK):
                        for start in range(0, len(owner_records), REINDEX_CHUNK):
                            tasks = []
                            for rec in owner_records[start:start + REINDEX_CHUNK]:
                                if rec.mime_type != MimeTypes.FOLDER.value:
                                    tasks.append(ds.files_get_file_by_id(rec.external_record_id, fields=ITEM_FIELDS))
                                else:
                                    tasks.append(ds.folders_get_folder_by_id(rec.external_record_id, fields=ITEM_FIELDS))
                            responses.extend(await asyncio.gather(*tasks, return_exceptions=True))

                    for record, response in zip(owner_records, responses):
                        if isinstance(response, BoxResponse) and response.code == BudgetExhausted.code:
                            held_by_cap += 1
                            continue
                        if self._refused_as_user(response):
                            # The same for an owner Box does not let the app act as now.
                            non_updated_records_batch.append(record)
                            continue
                        if isinstance(response, Exception) or not response.success:
                            self.logger.warning(f"Could not fetch record {record.record_name} ({record.external_record_id}) during reindex. It may be deleted.")
                            continue

                        entry_dict = self._to_dict(response.data)

                        if not entry_dict:
                            continue

                        update_result = await self._process_box_entry(
                            entry=entry_dict,
                            user_id=owner_id,
                            user_email="reindex_process",
                            record_group_id=owner_id,
                            ds=ds,
                            scope=scope,
                            # A reindex ("Manual index") is an explicit request to index these records: the switches
                            # that held them back on a sync do not hold them back again, as on the other connectors.
                            apply_indexing_switches=False,
                        )

                        if update_result:
                            if update_result.is_updated or update_result.is_new:
                                updated_records_batch.append((update_result.record, update_result.new_permissions or []))
                            else:
                                non_updated_records_batch.append(record)

                except Exception as ex:
                    log_skipped_part(self.logger, ex, f"Error reindexing batch for owner {owner_id}: {ex}")

            if held_by_cap:
                # Left as they are: a reindex asked for again next month, or after the cap is raised, reads them.
                self.logger.warning("box.reindex.held_by_cap", extra={"records": held_by_cap})

            # 3. Commit Updates
            if updated_records_batch:
                self.logger.debug(f"📝 Updating {len(updated_records_batch)} records that changed at source.")
                await self.data_entities_processor.on_new_records(updated_records_batch)

            # 4. Non-Updated Records
            if non_updated_records_batch:
                self.logger.debug(f"✅ Verified {len(non_updated_records_batch)} records (no changes).")
                await self.data_entities_processor.reindex_existing_records(non_updated_records_batch)

        except Exception as e:
            self.logger.error(f"Error during Box reindex: {e}", exc_info=True)
            raise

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

    def _should_include_file(self, entry: Dict, *, missing_date_excludes: bool = True) -> bool:
        """
        Determines if a file should be included based on the file extension filter and date filters.

        Args:
            entry: Box file entry dict
            missing_date_excludes: False to judge only by the values the entry holds: a date a date filter needs but
                the entry lacks does not exclude it.

        Returns:
            True if the file should be included, False otherwise
        """
        # Only filter files
        if entry.get('type') != 'file':
            return True

        # Get date filters from cache (performance optimization)
        modified_after, modified_before, created_after, created_before = getattr(
            self, '_cached_date_filters', (None, None, None, None)
        )

        # Parse Box timestamps
        modified_at_str = entry.get('modified_at')
        created_at_str = entry.get('created_at')

        modified_at = None
        created_at = None

        if modified_at_str:
            try:
                modified_at = datetime.fromisoformat(modified_at_str.replace('Z', '+00:00'))
                if modified_at.tzinfo is None:
                    modified_at = modified_at.replace(tzinfo=timezone.utc)
            except Exception as e:
                self.logger.debug(f"Could not parse modified_at for {entry.get('name')}: {e}")

        if created_at_str:
            try:
                created_at = datetime.fromisoformat(created_at_str.replace('Z', '+00:00'))
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)
            except Exception as e:
                self.logger.debug(f"Could not parse created_at for {entry.get('name')}: {e}")

        # Validate: If date filter is configured but file has no date, exclude it
        if (modified_after or modified_before) and missing_date_excludes:
            if not modified_at:
                self.logger.debug(f"Skipping {entry.get('name')}: no modified date available")
                return False

        if (created_after or created_before) and missing_date_excludes:
            if not created_at:
                self.logger.debug(f"Skipping {entry.get('name')}: no created date available")
                return False

        # Apply modified date filters
        if modified_at:
            if modified_after and modified_at < modified_after:
                self.logger.debug(f"Skipping {entry.get('name')}: modified {modified_at} before cutoff {modified_after}")
                return False
            if modified_before and modified_at > modified_before:
                self.logger.debug(f"Skipping {entry.get('name')}: modified {modified_at} after cutoff {modified_before}")
                return False

        # Apply created date filters
        if created_at:
            if created_after and created_at < created_after:
                self.logger.debug(f"Skipping {entry.get('name')}: created {created_at} before cutoff {created_after}")
                return False
            if created_before and created_at > created_before:
                self.logger.debug(f"Skipping {entry.get('name')}: created {created_at} after cutoff {created_before}")
                return False

        # Get the extensions filter
        extensions_filter = self.sync_filters.get(SyncFilterKey.FILE_EXTENSIONS)

        # If no filter configured or filter is empty, allow all files
        if extensions_filter is None or extensions_filter.is_empty():
            return True

        # Get the file extension from the entry name
        entry_name = entry.get('name', '')
        file_extension = None
        if entry_name and "." in entry_name:
            file_extension = entry_name.rsplit(".", 1)[-1].lower()

        # Handle files without extensions
        if file_extension is None:
            operator = extensions_filter.get_operator()
            operator_str = operator.value if hasattr(operator, 'value') else str(operator)
            return operator_str == FilterOperator.NOT_IN

        # Get the list of extensions from the filter value
        allowed_extensions = extensions_filter.value
        if not isinstance(allowed_extensions, list):
            return True  # Invalid filter value, allow the file

        # Normalize extensions (lowercase, without dots)
        normalized_extensions = [ext.lower().lstrip(".") for ext in allowed_extensions]

        # Apply the filter based on operator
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

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> FilterOptionsResponse:
        """Options for the folder and owner filters (``pickers.BoxFilterPickers``)."""
        if self._pickers is None:
            self._pickers = BoxFilterPickers(self)
        if filter_key == SyncFilterKey.FOLDER_IDS.value:
            return await self._pickers.folders(page, limit, search, cursor)
        if filter_key == SyncFilterKey.OWNER_IDS.value:
            return await self._pickers.owners(page, limit, search, cursor)
        raise ValueError(f"Unsupported filter key: {filter_key}")

    async def get_filter_option_labels(self, filter_key: str, values: list[str]) -> list[FilterOption] | None:
        if self._pickers is None:
            self._pickers = BoxFilterPickers(self)
        if filter_key == SyncFilterKey.FOLDER_IDS.value:
            return await self._pickers.folder_labels(values)
        if filter_key == SyncFilterKey.OWNER_IDS.value:
            return await self._pickers.owner_labels(values)
        return None
