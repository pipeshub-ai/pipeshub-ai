import asyncio
import contextlib
import contextvars
import functools
import itertools
import logging
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from enum import Enum
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Iterable, Literal, NamedTuple, Optional, overload

from app import platform_events
from app.config import file_types
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    AccessLimit,
    AccessRule,
    AppStatus,
    CollectionNames,
    Connectors,
    DeleteSource,
    EntityRelations,
    EventTypes,
    MimeTypes,
    OriginTypes,
    PermissionModel,
    ProgressStatus,
    RecordRelations,
)
from app.connectors.core.base.connector.listed_authenticators import (
    add_listed_authenticator,
    read_listed_authenticators,
)
from app.connectors.core.base.connector.source_user_listing import (
    Presence,
    SourceUserListing,
)
from app.connectors.core.base.content_cache.types import StoredRow
from app.connectors.core.base.data_processor.chat_author_backfill import start_chat_author_backfill
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTERS_BACKFILL_VERSION,
    COMMENTERS_BACKFILLED_FIELD,
    writes_commenters,
)
from app.connectors.core.base.data_processor.indexing_off_deindex import (
    DeindexScope,
    load_deindex_scope,
)
from app.connectors.core.base.data_processor.link_phase1 import (
    collecting_link_facts,
    flush_link_facts,
    prepare_record_links,
)
from app.connectors.core.base.data_processor.link_phase2 import (
    LinkRunner,
    LinkWork,
    collecting_link_work,
    current_link_work,
)
from app.connectors.core.base.data_processor.partial_marks import PARTIAL_MARK_OF
from app.connectors.core.base.data_processor.permission_sync_gate import (
    AccessLimitOwed,
    note_limited,
    permission_sync_licensed,
)
from app.connectors.core.base.data_processor.permission_sync_gate import gated as _gated
from app.connectors.core.base.data_processor.pr_links import Linked, write_modifies
from app.connectors.core.base.data_processor.record_organizations import (
    link_record_organization,
)
from app.connectors.core.base.data_processor.record_people import (
    commenters_only,
    link_record_people,
)
from app.connectors.core.base.data_processor.source_accounts import (
    ACCOUNTS,
    AUTHENTICATOR,
    NOT_SOURCE_ACCOUNTS,
    SourceAccountGraph,
    SourceAccountModeUnread,
    SourceAccounts,
    account_node_id,
    grant_fence,
    graph_mode_key,
)
from app.connectors.core.base.data_processor.storage_cleanup import StorageCleanupHelper
from app.connectors.core.base.data_processor.system_files import (
    is_office_lock_file,
    is_system_file_name,
)
from app.connectors.core.base.data_store.data_store import (
    DataStoreProvider,
    TransactionStore,
)
from app.connectors.core.base.data_store.graph_data_store import (
    CONFLICT_RETRIES,
    ends_explicit_transaction,
    ensure_written,
    in_store_transaction,
    is_retryable,
    is_timeout,
    is_transient_conflict,
    is_write_conflict,
    mark_conflict_retries_spent,
    retried_transaction_timeout,
    retries_timeouts,
    retry_on_deadlock,
    take_timeout_retry,
    wait_out_conflict,
    wait_out_timeout,
    will_retry,
)
from app.connectors.core.base.version_time import carry_version_time
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.interfaces.connector.apps import App, AppGroup
from app.connectors.core.sql.graph_links import move_incoming_relations
from app.connectors.core.sync import record_changes
from app.connectors.core.sync.full_sync_coverage import (
    ACCESS_PLACED,
    ACCESS_READ,
    GRANTS_READ,
    GROUP_MEMBERS_UNSURE,
    GROUP_MEMBERSHIP,
    GROUP_WRITTEN_WITHOUT_MEMBERS,
    INHERITANCE_KEPT,
    PERMISSIONS_REWRITTEN,
    FullSyncSeen,
)
from app.connectors.core.sync.record_changes import RecordChange
from app.connectors.core.sync.run_context import (
    RecordOutcome,
    SkipReason,
    SyncRunStats,
    current_run_stats,
    get_run_sync_id,
    held_permission_skips,
)
from app.connectors.core.sync.sync_progress import (
    ChangeKind,
    SyncPhase,
    SyncProgress,
    current_sync_progress,
)
from app.connectors.services.reindex_force import (
    user_forced_intent_id,
    user_forced_reindex,
)
from app.core.org_context import for_org
from app.exceptions.graph_db_exceptions import (
    GraphMemoryLimitError,
    RecordSchemaNarrowError,
)
from app.models import content_state
from app.models.content_state import CONTENT_STATE_PROPERTY, ContentState
from app.models.entities import (
    ATTACHMENT_CARRIER_TYPES,
    AppMetadata,
    AppRole,
    AppUser,
    AppUserGroup,
    Commenter,
    CommentRecord,
    FileRecord,
    LinkPublicStatus,
    LinkRecord,
    MailRecord,
    MessageRecord,
    Person,
    ProjectRecord,
    PullRequestRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    RelatedExternalRecord,
    SQLTableRecord,
    SQLViewRecord,
    TicketRecord,
    User,
    WebpageRecord,
)
from app.models.permission import EntityType, Permission, PermissionType, read_role
from app.modules.code_graph import deleted_files
from app.modules.code_graph.build_state import (
    sync_point_key_for as code_build_state_key,
)
from app.modules.indexing import embed_resume, refresh_intent
from app.modules.indexing.connector_off_events import INDEXED_REVISION_FIELD
from app.modules.indexing.parse_now_marker import PARSE_NOW_STATUS
from app.modules.indexing.record_diagnostics import (
    FIRST_QUEUED_AT,
    INDEXING_ATTEMPTS,
    REBUILD_CLAIM,
    WriteKind,
)
from app.modules.indexing.record_diagnostics import reference as run_reference
from app.modules.parsers.code_parser.file_role import FileRole
from app.modules.record_metadata.projection import clear_projection
from app.schema.node_validator import SchemaValidationError
from app.services.cache.invalidation_hooks import (
    notify_connector_permissions_changed,
    notify_connector_slice_committed,
    notify_connector_sync_completed,
    notify_kb_records_changed,
    notify_principals_changed,
)
from app.services.featureflag.platform_settings import is_soft_delete_enabled
from app.services.graph_db.common.record_visibility import (
    HAS_INDEXED_COPY,
    PENDING_VIRTUAL_RECORD_ID,
    RecordVisibility,
    in_connector_trash,
    is_live_record,
)
from app.services.graph_db.common.utils import (
    positive_min,
    record_created_at_insert_only,
)
from app.services.graph_db.conditions import EQ, NOT_TRUE, Cond
from app.services.graph_db.errors import UndeclaredEdgeCollectionsError
from app.services.graph_db.interface.graph_db_provider import (
    FOLDER_CHANGED_DURING_DELETE_MESSAGE,
    REVISION_BOUND_FIELDS,
    FolderChangedDuringDelete,
    IGraphDBProvider,
)
from app.services.graph_db.push_claim import (
    KB_DELETING_STATUS,
    PushClaim,
    PushExpect,
    PushSet,
)
from app.services.messaging.config import Topic
from app.services.messaging.interface.producer import SEND_UNCONFIRMED
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.record_titles import (
    DELETE as TITLE_DELETE,
)
from app.services.messaging.record_titles import (
    UPSERT as TITLE_UPSERT,
)
from app.services.messaging.record_titles import (
    build_record_title_message,
    clean_record_title,
)
from app.services.messaging.utils import MessagingUtils
from app.services.permissions.access_status import stored_warnings
from app.services.permissions.mode import scope_fields_enabled
from app.services.permissions.structure_generation import (
    ScopeGenerationConflict,
    leaving_vrids,
)
from app.services.vector_db.membership import (
    record_group_id_from_edge,
    remaining_record_keys,
)
from app.utils.error_class import error_text, log_skipped_part
from app.utils.logging_fields import log_event
from app.utils.retry import retry_async
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.time_ordered_id import new_time_ordered_id
from app.utils.user_errors import (
    GENERATED_NOT_PARSED,
    GENERATED_SYMBOLS_ONLY,
    INDEXING_STOPPED,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.models.blocks import FileChangeMetadata
    from app.services.messaging.interface.producer import IMessagingProducer

# (org_id, old_path, new_path, owner): owner is the record's virtual_record_id,
# or for a record with no content of its own (a folder) the tuple of vrids
# stored beneath it, or None when neither is known.
PendingMove = tuple[str, str, str, str | tuple[str, ...] | None]

_NO_OLD_PATH = object()  # sentinel: "no pre-computed old_path supplied"

# The nodes the writes inside one _sync_transaction touched, as
# (connector_id, collection, node_id). Moved into the full sync's seen set only
# once that transaction commits: a write that rolled back did not happen.
_PENDING_FULL_SYNC_SEEN: contextvars.ContextVar[set[tuple[str, str, str]] | None] = (
    contextvars.ContextVar("pending_full_sync_seen", default=None)
)

# The record counts the writes inside one _sync_transaction add to the running sync,
# folded into the enclosing transaction or the run only once this one commits: a
# write that rolled back did not happen, and a retry counts it again from nothing.
_PENDING_RUN_STATS: contextvars.ContextVar[SyncRunStats | None] = contextvars.ContextVar(
    "pending_run_stats", default=None
)

# The records the writes inside one _sync_transaction found, for the progress of the sync that wrote them. Counted only
# once the outermost transaction commits, as the run stats are: a batch that rolled back found nothing anyone can open.
_PENDING_PROGRESS_NOTES: contextvars.ContextVar[list[tuple[SyncProgress, str, ChangeKind]] | None] = contextvars.ContextVar(
    "pending_progress_notes", default=None
)

# The records the writes inside one _sync_transaction created or changed, as (record, outcome), while a record change
# listener wants the write (None otherwise). Folded into the enclosing transaction, and handed to the listeners only when
# the outermost one commits.
_PENDING_RECORD_CHANGES: contextvars.ContextVar[list[tuple[Record, RecordOutcome]] | None] = contextvars.ContextVar(
    "pending_record_changes", default=None
)
_REPORTED_OUTCOMES = (RecordOutcome.NEW, RecordOutcome.UPDATED)
# The collections a commenter edge ends in: a member, or a person node of the org.
_PERSON_COLLECTIONS = frozenset({CollectionNames.USERS.value, CollectionNames.PEOPLE.value})


def _collect_record_change(record: Record, outcome: RecordOutcome | None) -> None:
    """Note a record write for the record change listeners, when one wants the transaction's writes."""
    # Flagged again only by the listeners' answer to this write, after its commit; with no listener, never.
    record._record_events = False
    if outcome in _REPORTED_OUTCOMES and (changes := _PENDING_RECORD_CHANGES.get()) is not None:
        changes.append((record, outcome))


class AuthenticatorLink(str, Enum):
    LINKED = "linked"
    UNLINKED = "unlinked"
    UNCHANGED = "unchanged"


@dataclass(frozen=True)
class AuthenticatorLinkResult:
    outcome: AuthenticatorLink
    authenticator_user_id: str | None = None
    source_email: str | None = None
    # The graph key of the user a link was written for this call (new or kept), for the check after the commit.
    linked_key: str | None = field(default=None, compare=False, repr=False)
    # Whether the account itself was written, which can change who reads through it while the user's link stays as it was.
    account_written: bool = field(default=False, compare=False, repr=False)


class ReindexSuperseded(RuntimeError):
    """A sync of the connector ran while a reindex read the source: the reindex's write is dropped, since the sync's
    write may come from a later read of the source."""


@dataclass
class SyncStamp:
    """The connector's sync state when a reindex began: its writes commit only while it still holds (see :func:`unless_synced_since`)."""

    connector_id: str
    #: The app document's fields a sync's start and end move; None when a sync was already running, so nothing the reindex
    #: read is safe to write.
    expected: dict[str, Any] | None
    #: Syncs started in this process: a fence no failed status write can lose.
    started_here: int = 0
    tripped: bool = False

    async def check(self, tx_store: TransactionStore) -> None:
        from app.connectors.core.base.connector.connector_service import (
            connector_sync_lock,
            syncs_started,
        )

        if (
            self.expected is None
            or connector_sync_lock(self.connector_id).locked()
            or syncs_started(self.connector_id) != self.started_here
            or not await tx_store.lock_app_if_unchanged(self.connector_id, self.expected)
        ):
            self.tripped = True
            raise ReindexSuperseded(f"a sync of connector {self.connector_id} ran while this reindex read the source")


#: How long a user-link pass's mark counts as a running pass (see `unless_synced_since`); the pass rewrites it 4 times as often.
USER_LINK_MARK_TTL_MS = 120_000

_REINDEX_STAMP: contextvars.ContextVar[SyncStamp | None] = contextvars.ContextVar("reindex_sync_stamp", default=None)

_EXTERNAL_MEMBER: contextvars.ContextVar[Callable[[str], bool] | None] = contextvars.ContextVar("external_member", default=None)


@contextlib.contextmanager
def members_with_grants(is_external: Callable[[str], bool]) -> Iterator[None]:
    """A record grant saved inside to a person for whom ``is_external(email)`` holds gives them their membership of the
    connector's app in the same transaction. Saved afterwards, a refused write (:class:`ReindexSuperseded`) in between
    would leave the grant without it."""
    token = _EXTERNAL_MEMBER.set(is_external)
    try:
        yield
    finally:
        _EXTERNAL_MEMBER.reset(token)


#: Most records a user's reindex may name and still go on the priority topic, ahead of the connectors' backlog.
PRIORITY_REINDEX_MAX_RECORDS = 100
_PRIORITY_REINDEX: contextvars.ContextVar[bool] = contextvars.ContextVar("priority_reindex", default=False)


@contextlib.contextmanager
def priority_reindex() -> Iterator[None]:
    """Reindex events published inside go to the priority topic when a batch is small: a user asked for these records."""
    token = _PRIORITY_REINDEX.set(True)
    try:
        yield
    finally:
        _PRIORITY_REINDEX.reset(token)


def _record_events_topic(count: int) -> str:
    """The topic of ``count`` record events: the priority one inside :func:`priority_reindex` for a small batch, else the normal one."""
    small = _PRIORITY_REINDEX.get() and count <= PRIORITY_REINDEX_MAX_RECORDS
    return Topic.RECORD_EVENTS_PRIORITY.value if small else Topic.RECORD_EVENTS.value


#: Set by a connector whose re-index is not to take a single grant away once a sync has run (:meth:`_removal_transaction`).
removals_refused_after_a_sync: contextvars.ContextVar[bool] = contextvars.ContextVar("removals_refused_after_a_sync", default=False)


def current_reindex_stamp() -> SyncStamp | None:
    """The stamp the writes of the re-index running here are bound to (:func:`unless_synced_since`); None outside one."""
    return _REINDEX_STAMP.get()


@contextlib.asynccontextmanager
async def unless_synced_since(graph_provider: IGraphDBProvider, connector_id: str) -> AsyncIterator[SyncStamp]:
    """Inside this block, every connector write (:meth:`DataSourceEntitiesProcessor._sync_transaction`) commits only while no
    sync of the connector has started since the block began; otherwise it rolls back with :class:`ReindexSuperseded`.

    A reindex reads a record's access from the source and writes it. A sync that read the source after it and wrote first
    would otherwise be overwritten with the older access, re-granting what the source had just taken away.
    """
    from app.connectors.core.base.connector.connector_service import (
        connector_sync_lock,
        syncs_started,
    )

    started_here = syncs_started(connector_id)
    # A failed read is an error, not a sign that a sync ran.
    app = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
    # A running user-link pass, in any process, rewrites its mark every USER_LINK_MARK_TTL_MS / 4; a mark that is not older
    # than the TTL may be one, whatever ran since. A pass that ended or crashed stops counting once its mark is that old.
    # shortcut: the mark is the pass's clock and the age this process's; clocks more than 1/4 of the TTL apart can hide a
    # running pass. Stamp the mark with the store's own time if hosts can drift that far.
    link_mark = app.get(ConnectorStateKeys.USER_LINK_STARTED_AT) if app else None
    running = (
        not app
        or connector_sync_lock(connector_id).locked()
        or app.get("status") in (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value)
        or (link_mark is not None and get_epoch_timestamp_in_ms() - link_mark < USER_LINK_MARK_TTL_MS)
    )
    # Not the status: a sync queued for a slot has not read the source, and its start moves the start time.
    stamp = SyncStamp(connector_id, None if running else {
        ConnectorStateKeys.LAST_SYNC_STARTED_AT: app.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT),
        ConnectorStateKeys.LAST_SYNC_FINISHED_AT: app.get(ConnectorStateKeys.LAST_SYNC_FINISHED_AT),
    }, started_here)
    token = _REINDEX_STAMP.set(stamp)
    try:
        yield stamp
    finally:
        _REINDEX_STAMP.reset(token)


def _stats_sink() -> SyncRunStats:
    """Where a record outcome is counted: the open transaction's tally, else the run's; outside both, nowhere."""
    return _PENDING_RUN_STATS.get() or current_run_stats() or SyncRunStats()


def _count_deleted(result: dict | None) -> None:
    """Count what a committed delete removed or trashed, descendants included; a no-op delete adds 0."""
    _stats_sink().records[RecordOutcome.DELETED] += len((result or {}).get("deleted_records") or [])


def _merged_delete_results(results: list[dict]) -> dict:
    """One answer for a delete whose trashed and live roots were handled apart; a failure of either is the answer."""
    failed = next((r for r in results if not (r or {}).get("success", False)), None)
    if failed is not None or len(results) == 1:
        return results[0] if failed is None else failed
    merged = {k: v for r in results for k, v in r.items()}
    for key in ("deleted_records", "failed_records"):
        merged[key] = [row for r in results for row in r.get(key) or []]
    for key in ("total_requested", "successfully_deleted", "failed_count"):
        merged[key] = sum(r.get(key) or 0 for r in results)
    return merged


class RestoreRefused(Exception):
    """A restore that would break something, so nothing was restored.

    ``reason`` is written for the person who asked, and says what to do next.
    """

    def __init__(self, code: int, reason: str, **details: object) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.details = details


def _same_source_refusal(record_id: str, external_id: str) -> RestoreRefused:
    return RestoreRefused(
        409,
        "Two of the items being restored came from the same source item, so only one of them "
        "can come back. Restore them one at a time, starting with the one you want to keep.",
        blockedRecordId=record_id,
        external_id=external_id,
    )


# ~39 bytes per vrid in the move-tree JSON body; Node accepts 10 MB.
_MAX_FOLDER_MOVE_VRIDS = 100_000


def _owner_within(owner: str | tuple[str, ...] | None, vrids: set[str]) -> bool:
    """True when a PendingMove's content is all among *vrids* (an owner that
    names no content is never claimed)."""
    if isinstance(owner, str):
        return owner in vrids
    return bool(owner) and set(owner) <= vrids

ARANGO_NODE_ID_PARTS = 2 # ArangoDB node IDs are in format "collection/id"

# Permission hierarchy for comparing and upgrading permissions
# Higher number = higher permission level
PERMISSION_HIERARCHY = {
    "READER": 1,
    "COMMENTER": 2,
    "WRITER": 3,
    "OWNER": 4,
}

@dataclass
class RecordGroupWithPermissions:
    record_group: RecordGroup
    users: list[tuple[AppUser, Permission]]
    user_groups: list[tuple[AppUserGroup, Permission]]
    anyone_with_link: bool = False
    anyone_same_org: bool = False
    anyone_same_domain: bool = False


@dataclass
class UserGroupWithMembers:
    user_group: AppUserGroup
    users: list[tuple[AppUser, Permission]]


_DELETE_CONFLICT_ATTEMPTS = 3
# Bounds the walk up a chain of trashed ancestors; a longer or cyclic chain falls back to the group.
_MAX_ANCESTOR_HOPS = 32

# Records written per transaction by on_new_records: one commit per slice rather
# than per statement, bounded so a slice stays inside the transaction timeout.
_RECORDS_PER_TRANSACTION = 100
# Records one content-state read or write covers: a large space is stated in bounded statements, and since only
# changed states are written, a run stopped part way picks up where it stopped.
CONTENT_STATE_BATCH = 1_000
# People linked per transaction by on_new_app_users, for the same reason: thousands of them outlast the timeout.
_PEOPLE_PER_TRANSACTION = 500
# A slice runs in a real transaction even where they are off by default (NEO4J_EXPLICIT_TRANSACTIONS=false), so a
# timeout rolls it back whole and it can be written again; its timeouts are classified with the same mode.
_SLICE_EXPLICIT = True
# The kinds of record whose links a connector reads: their related records are their references.
_LINK_HOLDER_TYPES = (
    TicketRecord, ProjectRecord, SQLTableRecord, SQLViewRecord, MessageRecord, PullRequestRecord, WebpageRecord,
)

# The statuses a connector leaves on a record it has no opinion about.
_SYNC_DEFAULT_STATUSES = frozenset({ProgressStatus.QUEUED.value, ProgressStatus.NOT_STARTED.value})


class _DeleteFailed(Exception):
    """Leaves a delete's transaction by rolling it back."""


class _BatchLookups:
    """The store of one ``on_new_records`` call, answering a repeated lookup of a
    group, user, user group, role or person from the first answer.

    Only what was found is kept: a missing record group is created as a stub
    right after the miss and has to be found by the next record, and so is a
    missing person. Safe because ``on_new_records`` writes no user, user group
    or role, never changes a record group's id or deletes a person, and a caller
    reads only the id from the answer. A user looked up by its source id is
    kept when missing too, as no user is written here. Every other call goes to
    the store unchanged.
    """

    _KEPT = frozenset({
        "get_record_group_by_external_id",
        "get_user_by_email",
        "get_user_group_by_external_id",
        "get_app_role_by_external_id",
        "get_user_by_source_id",
        "get_person_by_email",
        "get_person_by_source_key",
    })
    # Kept when missing as well: nothing in ``on_new_records`` creates them.
    _KEPT_MISSING = frozenset({"get_user_by_source_id"})

    # Writes that cannot store a record under an external id or key this batch read as missing: edges and people.
    # Any other write, except the record upserts that name what they store, forgets every such miss.
    _KEEP_MISSES_ACROSS = frozenset({
        "batch_create_edges", "create_edges_if_absent", "create_inherit_permissions_relation_record",
        "create_record_relation", "delete_access_edges_of_missing_records", "delete_edges_to", "link_record_to_group", "replace_edges_to",
        "replace_record_entity_relations", "upsert_person_by_email", "upsert_person_by_source_key",
        "lock_stored_records",     # writes back the org a stored record has
    })

    # Calls that neither read nor delete entityRelations edges, record-to-record nodeRelations or inheritPermissions
    # edges, nor delete a node one may point at: a write held back may run after them. Any other call sends the held
    # writes first.
    _AFTER_HELD_WRITES = frozenset({
        "get_record_group_by_external_id", "get_user_by_email", "get_user_group_by_external_id", "get_app_role_by_external_id",
        "get_user_by_source_id", "get_person_by_email", "get_person_by_source_key", "get_record_by_external_id", "get_record_by_key",
        "batch_upsert_records", "link_record_to_group", "create_record_relation", "create_inherit_permissions_relation_record",
        "replace_edges_to", "upsert_person_by_email", "upsert_person_by_source_key",     # replace_edges_to: permission edges here
        "lock_stored_records",
    })
    _HELD_MAX = 500

    def __init__(self, store: TransactionStore) -> None:
        self._store = store
        self._found: dict[tuple, Any] = {}
        # entityRelations replaces held back to send as one, by record, all of one (collections, origin, kept types)
        self._held: dict[str, list[dict]] = {}
        self._held_shape: tuple | None = None
        # record-to-record edges held back, by edge collection, in the order they were asked for (a later one wins)
        self._held_edges: dict[str, list[dict]] = {}
        provider = getattr(store, "graph_provider", None)
        self._hold = getattr(provider, "defers_writes", False) is True and callable(getattr(store, "replace_records_entity_relations", None))
        # Records this batch read as not stored, by (connector, external id) and by key, until a write may store them.
        self._missing_external: set[tuple[str, str]] = set()
        self._missing_keys: set[str] = set()
        # Those whose access edges were removed when they were read as missing: they are not cleared a second time.
        self.cleared_keys: set[str] = set()

    @classmethod
    async def prefetched(cls, store: TransactionStore, records: list[Record]) -> "_BatchLookups":
        """The lookups of one slice, with which of its records are stored already read (``prefetch_records``)."""
        lookups = cls(store)
        await lookups.prefetch_records(records)
        return lookups

    async def prefetch_records(self, records: list[Record]) -> None:
        """Read in one query per connector which of the batch's records are stored, by external id and by key, so a
        record that is not stored is not looked up again on its own. A failed read raises, as every read here does."""
        by_connector: dict[str, set[str]] = {}
        keys: set[str] = set()
        for record in records:
            if record.connector_id and record.external_record_id:
                by_connector.setdefault(record.connector_id, set()).add(record.external_record_id)
            if record.id:
                keys.add(record.id)
        for connector_id, external_ids in by_connector.items():
            found = await self._store.get_records_by_external_ids(connector_id, sorted(external_ids))
            if isinstance(found, dict):      # only an answer of the documented shape says what is missing
                self._missing_external.update((connector_id, x) for x in external_ids if x not in found)
        if keys:
            stored = await self._store.get_nodes_by_field_in(
                CollectionNames.RECORDS.value, "_key", sorted(keys), ["_key"], raise_on_error=True,
            )
            if isinstance(stored, list):
                present = {str(d.get("_key")) for d in stored if isinstance(d, dict)}
                missing = keys - present
                self._missing_keys.update(missing)
                if missing:
                    # First, before anything of the slice is written: what its records get now stays.
                    await self._store.delete_access_edges_of_missing_records(sorted(missing))
                    self.cleared_keys |= missing

    def _stored_now(self, name: str, args: tuple, kwargs: dict) -> None:
        """A write is about to run: forget the misses it may turn into records."""
        if name in self._KEEP_MISSES_ACROSS or not (self._missing_external or self._missing_keys):
            return
        if name in ("batch_upsert_records", "upsert_record_under_parent"):
            written = args[0] if args else kwargs.get("records", kwargs.get("record"))
            for record in written if isinstance(written, list) else [written]:
                self._missing_external.discard((getattr(record, "connector_id", None), getattr(record, "external_record_id", None)))
                self._missing_keys.discard(getattr(record, "id", None))
            return
        self._missing_external.clear()
        self._missing_keys.clear()

    async def replace_record_entity_relations(
        self, record_id: str, to_collections: list[str], origin: str, edges: list[dict], *, keep_edge_types: Collection[str] = (),
    ) -> frozenset[str] | None:
        """Held back where the store fails the whole transaction on a failed write (``defers_writes``), and
        sent with the slice's others by ``flush``; sent now everywhere else. The people the record is saved without
        (``IGraphDBProvider.replace_record_entity_relations``); None while held: ``flush`` returns them."""
        if not self._hold:
            return await self._store.replace_record_entity_relations(record_id, to_collections, origin, edges, keep_edge_types=keep_edge_types)
        if not record_id or not to_collections or not origin:
            raise ValueError("replacing a record's entity relations needs a record, collections and an origin")
        shape = (tuple(to_collections), origin, frozenset(keep_edge_types))
        # a second replace of one record keeps the kept-type edges of the first, so it is not merged into it
        if self._held and (shape != self._held_shape or record_id in self._held or len(self._held) >= self._HELD_MAX):
            await self.flush()
        self._held_shape = shape
        self._held[record_id] = list(edges)
        return None

    async def create_record_relation(self, from_record_id: str, to_record_id: str, relation_type: str) -> None:
        if not self._hold:
            return await self._store.create_record_relation(from_record_id, to_record_id, relation_type)
        now = get_epoch_timestamp_in_ms()
        await self._hold_edge(CollectionNames.NODE_RELATIONS.value, {
            "from_id": from_record_id, "from_collection": CollectionNames.RECORDS.value, "to_id": to_record_id,
            "to_collection": CollectionNames.RECORDS.value, "relationshipType": relation_type, "createdAtTimestamp": now, "updatedAtTimestamp": now,
        })
        return None

    async def create_inherit_permissions_relation_record(self, child_record_id: str, parent_record_id: str) -> None:
        if not self._hold:
            return await self._store.create_inherit_permissions_relation_record(child_record_id, parent_record_id)
        now = get_epoch_timestamp_in_ms()
        await self._hold_edge(CollectionNames.INHERIT_PERMISSIONS.value, {
            "from_id": child_record_id, "from_collection": CollectionNames.RECORDS.value, "to_id": parent_record_id,
            "to_collection": CollectionNames.RECORDS.value, "createdAtTimestamp": now, "updatedAtTimestamp": now,
        })
        return None

    async def _hold_edge(self, collection: str, edge: dict) -> None:
        if sum(map(len, self._held_edges.values())) >= self._HELD_MAX:
            await self.flush()
        self._held_edges.setdefault(collection, []).append(edge)

    async def flush(self) -> dict[str, frozenset[str]]:
        """Send the held writes: the entity-relations replaces in one call, the edges in one call per collection.
        Before the slice commits, and before any call that may see them. By record, the people a held replace saved
        it without."""
        gone: dict[str, frozenset[str]] = {}
        if self._held:
            held, (collections, origin, keep) = self._held, self._held_shape
            self._held, self._held_shape = {}, None
            gone = await self._store.replace_records_entity_relations(held, list(collections), origin, keep_edge_types=keep) or {}
        while self._held_edges:
            collection, edges = self._held_edges.popitem()
            await self._store.batch_create_edges(edges, collection=collection)
        return gone

    async def get_record_by_external_id(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        connector_id = kwargs.get("connector_id", args[0] if args else None)
        external_id = kwargs.get("external_id", args[1] if len(args) > 1 else None)
        if (connector_id, external_id) in self._missing_external:
            return None      # not stored at any visibility
        return await self._store.get_record_by_external_id(*args, **kwargs)

    async def get_record_by_key(self, key: str, **kwargs: Any) -> Any:  # noqa: ANN401
        if key in self._missing_keys:
            return None
        return await self._store.get_record_by_key(key, **kwargs)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        attr = getattr(self._store, name)
        if (self._held or self._held_edges) and name not in self._AFTER_HELD_WRITES and asyncio.iscoroutinefunction(attr):    # a plain function reads nothing stored
            async def after_held(*args: object, **kwargs: object) -> object:
                await self.flush()
                return await getattr(self, name)(*args, **kwargs)

            return after_held
        if name not in self._KEPT:
            if not callable(attr) or name.startswith(("get_", "is_", "_")):
                return attr

            def write(*args: object, **kwargs: object) -> object:
                self._stored_now(name, args, kwargs)
                return attr(*args, **kwargs)

            return write

        async def lookup(*args: object, **kwargs: object) -> object:
            key = (name, args, tuple(sorted(kwargs.items())))
            if key in self._found:
                return self._found[key]
            value = await attr(*args, **kwargs)
            if value is not None or name in self._KEPT_MISSING:
                self._found[key] = value
            return value

        return lookup

#: Connectors whose records may take their access from a record group of their own (see `Record.access_group_external_id`): a write that
#: names none keeps the stored one.
ACCESS_GROUP_CONNECTORS = frozenset({Connectors.JIRA})


class AccessGroupMissing(RuntimeError):
    """A record names an access group that is not in the graph."""


def _edge_group(edge: dict, end: str) -> str | None:
    """The record group at one end (``"_to"`` / ``"_from"``) of an edge, in the shape ArangoDB gives
    (``"recordGroups/<id>"``) or the generic one (``to_id`` with ``to_collection``); None for any other node."""
    groups = CollectionNames.RECORD_GROUPS.value
    ref = str(edge.get(end) or "")
    if ref.startswith(f"{groups}/"):
        return ref.split("/", 1)[1]
    side = end.lstrip("_")
    return str(edge[f"{side}_id"]) if edge.get(f"{side}_collection") == groups and edge.get(f"{side}_id") else None


class SavedRecords(NamedTuple):
    """What ``on_new_records(..., report=True)`` did with the records it was given.

    ``saved``: written, or found already up to date. ``quarantined``: ids of the records the schema
    refused, which a re-run refuses again. A record in neither was skipped (in the trash, owned
    elsewhere, not content).
    """

    saved: list[Record]
    quarantined: list[str]


class ParentPlacement(NamedTuple):
    """Where a record takes its audience, and whether browse hangs off the group.

    A Jira story keeps its epic as the browse parent and still takes permissions
    from the project. Treating that like a parent in another group listed the
    story at the project root and left the epic empty.
    """

    permissions_from_group: bool
    parent_outside_group: bool


class PushClaimRefused(Exception):
    """A push's conditional claim did not apply; ``claim`` says why. Raised inside the transaction, so it rolls back."""

    def __init__(self, claim: PushClaim) -> None:
        super().__init__(claim.value)
        self.claim = claim


class PushRecordSkipped(Exception):
    """The record upsert skipped a pushed record (it is in the trash); the push rolls back and re-decides."""


@dataclass(frozen=True)
class PushOutcome:
    #: ``newRecord`` or ``updateRecord`` for a content change, else None.
    event: str | None
    #: Whether the event reached the broker. A False leaves the record for the stranded-record sweep.
    published: bool


def _edge_source_record_id(edge: dict) -> str | None:
    """The record an edge starts at, in either provider's shape, or None when it starts elsewhere.

    ArangoDB's ``get_edges_to_node`` answers its own edge documents (``_from``);
    Neo4j's answers the generic ``from_id``/``from_collection``.
    """
    if edge.get("from_id"):
        if edge.get("from_collection") != CollectionNames.RECORDS.value:
            return None
        return str(edge["from_id"])
    source = str(edge.get("_from", ""))
    prefix = f"{CollectionNames.RECORDS.value}/"
    if not source.startswith(prefix):
        return None
    return source[len(prefix):] or None


def _grant_edge(from_collection: str, from_id: str, record_id: str) -> dict:
    """A permission edge from a principal to a record, as ``batch_delete_edges`` takes it."""
    return {"from_id": from_id, "from_collection": from_collection, "to_id": record_id, "to_collection": CollectionNames.RECORDS.value}


def _not_stored(record: Record, reason: SkipReason) -> tuple[None, list]:
    """``_process_record``'s answer for a record it leaves unwritten, counted as skipped (a placeholder is not counted)."""
    if not record.is_placeholder:
        _stats_sink().skipped[reason] += 1
    return None, []


def _write_outcome(
    record: Record, existing_record: Record | None, *, restored: bool, renamed: bool,
) -> RecordOutcome | None:
    """What ``_process_record``'s write is for the running sync. A placeholder is a stand-in, not a
    record, so it counts nothing and the real record that replaces it counts new. A rename onto a
    new external id overwrites the record stored under its id, so it is a change."""
    if record.is_placeholder:
        return None
    if renamed:
        return RecordOutcome.UPDATED
    if existing_record is None or existing_record.is_placeholder:
        return RecordOutcome.NEW
    if restored or record.external_revision_id != existing_record.external_revision_id:
        return RecordOutcome.UPDATED
    return RecordOutcome.UNCHANGED


def _lost_write_conflict(error: BaseException) -> bool:
    """Whether a transaction lost an ArangoDB write conflict, so that a smaller one may get through: on a document it
    wrote, or on its connector's structure counter, which is written last. Indexing notes its own work on that same
    connector document, so a large batch that stays open for seconds can lose the counter on every attempt.

    A counter lost to another store's conflict (a Neo4j deadlock) does not count: that batch is run again as it was."""
    return is_write_conflict(error) or (
        isinstance(error, ScopeGenerationConflict) and error.__cause__ is not None and is_write_conflict(error.__cause__)
    )


def _moves_that_can_commit_alone(moves: Sequence[tuple[str, Record, list[Permission]]]) -> int:
    """How many of the first ``moves`` can be committed, any number of them, before the rest is.

    A connector sends a call that failed again as a whole. A move that was committed finds nothing at its old id then, and
    its record at the new one. Not so when another committed move put its record at that old id (``b`` to ``c``, then ``a``
    to ``b``): sent again, the first move would put that record over the one now at ``c``, which is deleted. So the moves
    end before the first one that joins two of them; it and all after it are committed together, last."""
    left: set[str] = set()
    taken: set[str] = set()
    for count, (old_id, record, _) in enumerate(moves):
        new_id = record.external_record_id
        if old_id in taken or new_id in left:
            return count
        left.add(old_id)
        taken.add(new_id)
    return len(moves)


def _owned_elsewhere(doc: object, org_id: str | None, connector_id: str | None = None) -> bool:
    """Whether a stored record (document or ``Record``) belongs to another org, or to
    another connector when ``connector_id`` is given. A field it lacks proves nothing.

    ``orgId`` here is the owner stamped on the stored row, compared with ``org_id`` (the org the processor is bound to). It is data
    being checked, not the source of the acting org, so it is recorded in the org-context baseline rather than read from the context."""
    if isinstance(doc, Record):
        doc = {"orgId": doc.org_id, "connectorId": doc.connector_id}
    if not isinstance(doc, dict):
        return False
    doc_org = doc.get("orgId")
    if isinstance(org_id, str) and org_id and doc_org and doc_org != org_id:
        return True
    doc_connector = doc.get("connectorId")
    return bool(connector_id and doc_connector and doc_connector != connector_id)


def _note_people_phase() -> None:
    """Users, groups and roles come first in most syncs; say so until content starts."""
    progress = current_sync_progress()
    if progress is not None and progress.phase is SyncPhase.STARTING:
        progress.enter_phase(SyncPhase.PEOPLE)
    elif progress is not None:
        progress.touch()


def _counted(removed: list[dict] | None) -> int:
    """How many of the records a store removed the connector's counts held (``counted_in_stats``, said by the store)."""
    return sum(1 for r in removed or [] if r.get("counted"))


def _note_removed(connector_id: str | None, count: int) -> None:
    if not connector_id or count <= 0:
        return
    progress = current_sync_progress(connector_id)
    if progress is not None:
        progress.note_removed(count)


# What a save of unchanged content does with each stored indexing status. Every
# status is in exactly one set (a unit test enforces it), so a new status cannot
# fall through to "queue it again on every sync" unnoticed.
#
# Outcomes indexing reached for this content. The same bytes give the same
# outcome, so they are kept: a sync is not a retry. A retry is asked for
# (Reindex), or follows a new revision.
INDEXING_OUTCOME_STATUSES = frozenset({
    ProgressStatus.COMPLETED.value,
    ProgressStatus.EMPTY.value,
    ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
    ProgressStatus.PASSWORD_PROTECTED.value,
    ProgressStatus.FAILED.value,
})
# Work already asked for. Its event exists, and the stranded-record sweep (QUEUED)
# or the stale IN_PROGRESS scan re-sends a lost one; another event would index
# the record twice.
INDEXING_PENDING_STATUSES = frozenset({
    ProgressStatus.QUEUED.value,
    ProgressStatus.IN_PROGRESS.value,
})
# Not indexed, for a reason the save may now answer: no event was acknowledged
# (NOT_STARTED), the connector chose not to index (AUTO_INDEX_OFF), or the record
# waits on something outside its content (PAUSED, ENABLE_MULTIMODAL_MODELS).
# SKIPPED is a stage status listed for completeness. The save's own status decides.
INDEXING_REOPENED_STATUSES = frozenset({
    ProgressStatus.NOT_STARTED.value,
    ProgressStatus.AUTO_INDEX_OFF.value,
    ProgressStatus.PAUSED.value,
    ProgressStatus.ENABLE_MULTIMODAL_MODELS.value,
    ProgressStatus.SKIPPED.value,
})


# What the save of a replaced file leaves alone (``_left_by_a_replaced_file``), by stored name: the status with the marks a
# new run starts with, and what a finished run wrote.
_HELD_BACK_FIELDS = ("indexingStatus", "queuedAtTimestamp", "firstQueuedAt", "indexingAttempts")
_INDEXED_FIELDS = (
    *_HELD_BACK_FIELDS, "md5Checksum", "parsingStatus", "extractionStatus", "processingStartedAt", "reason", "isVLMOcrProcessed",
)

# Which revision a stored version time was read for, and whether one is still owed.
_VERSION_FIELDS = ("source_version", "source_version_at", "source_version_revision", "source_version_pending_at")


def _leaves_its_parent(record: Record, stored: Record) -> bool:
    """Whether a save takes a record out of the parent it is stored under, which can take readers away: the saved
    access lists are dropped once it commits."""
    old = stored.parent_external_record_id
    return bool(old) and old != record.parent_external_record_id


def _requests_index_event(record: Record) -> bool:
    """Whether a saved record asked for an indexing event.

    A save leaves a record NOT_STARTED exactly when it wants one, and
    ``_mark_queued_after_publish`` moves it to QUEUED once the event is
    acknowledged. Every other status is an outcome, pending work or a choice
    not to index, so publishing for it would only repeat work.
    """
    return _status_requests_event(record, record.indexing_status)


def _status_requests_event(record: Record, status: str) -> bool:
    """``_requests_index_event`` for the status a save would store on *record*."""
    if status != ProgressStatus.NOT_STARTED.value:
        return False
    if record.is_internal or record.is_placeholder:
        return False
    # A Knowledge Base folder has no content to index.
    return not (
        record.origin == OriginTypes.UPLOAD
        and isinstance(record, FileRecord)
        and record.is_file is False
    )


def _system_file_reason(record: Record) -> str | None:
    """Why a synced file is not content, or None. A Knowledge Base upload is the user's
    explicit choice and is kept: a push that stores nothing is retried until its deadline."""
    if record.connector_name == Connectors.KNOWLEDGE_BASE:
        return None
    if not (isinstance(record, FileRecord) and record.is_file):
        return None
    if is_office_lock_file(record.record_name):
        return "office lock file"
    if is_system_file_name(record.record_name):
        return "operating system file"
    return None


def save_would_publish(incoming: Record, stored: StoredRow | None, *, publishes_event: bool = True) -> bool:
    """Whether saving *incoming* over the stored row *stored* (None: not stored yet) asks for an indexing event.

    The answer ``_process_record`` gives: it decides on the same helpers (``_saved_indexing``, ``_trash_outcome``,
    ``_status_requests_event``), so a connector that wants to know before it saves (the git source holds a record until
    its content is in place) never keeps a second copy of the rule. It reads *incoming* and never changes it.

    Not covered, because a stored row found by external id cannot say it: a record renamed onto the id of another stored
    row (``stored_under_its_id``), and an external id that belongs to another org. Both are rare for the callers that ask.
    """
    process = DataSourceEntitiesProcessor
    if incoming.is_placeholder or stored is not None:
        # the record as the save sees it: a stub is never indexed; a stored file keeps the mime it was stored under
        updates: dict[str, Any] = {}
        if incoming.is_placeholder:
            updates["indexing_status"] = ProgressStatus.AUTO_INDEX_OFF.value
        if stored is not None and hasattr(incoming, "mime_type"):
            mime = file_types.mime_to_store(incoming.mime_type, incoming.record_name, stored.mime, existing=True)
            if mime != incoming.mime_type:
                updates["mime_type"] = mime
        if updates:
            incoming = incoming.model_copy(update=updates)
    if stored is None:
        if _system_file_reason(incoming):
            return False
        return _status_requests_event(incoming, process._new_record_status(incoming.indexing_status))
    existing = _stored_view(stored)
    reindex_restored = False
    if existing.is_deleted:
        reindex_restored = process._trash_outcome(incoming, existing, publishes_event=publishes_event)
        if reindex_restored is None:
            return False
    saved = process._saved_indexing(
        incoming, existing, reindex_restored=reindex_restored, publishes_event=publishes_event, stored_role=stored.role,
    )
    return _status_requests_event(incoming, saved.final_status)


def _stored_view(row: StoredRow) -> SimpleNamespace:
    """A stored row as the fields the save helpers read from the stored ``Record``."""
    try:
        delete_source = DeleteSource(row.delete_source) if row.delete_source else None
    except ValueError:
        delete_source = None  # an unknown source is never restored
    return SimpleNamespace(
        external_revision_id=row.revision, mime_type=row.mime, record_name=row.name, indexing_status=row.status,
        is_placeholder=row.placeholder, is_deleted=row.trashed, delete_source=delete_source,
        reason=row.reason,
    )


@dataclass(frozen=True, slots=True)
class SavedIndexing:
    keeps: bool
    status: str
    final_status: str


class DataSourceEntitiesProcessor:
    ATTACHMENT_CONTAINER_TYPES = list(ATTACHMENT_CARRIER_TYPES)

    # A record of these inherits from the groups it is shared into (a channel, a
    # team). Drive and Box share one user's copy, which lends no audience.
    COMPLETE_SHARED_GROUP_CONNECTORS = (Connectors.SLACK_WORKSPACE, Connectors.LINEAR)

    # Record relation types that connectors create for related external records
    # Used for cleanup when related_external_records changes
    LINK_RELATION_TYPES = [
        RecordRelations.BLOCKS.value,
        RecordRelations.DUPLICATES.value,
        RecordRelations.DEPENDS_ON.value,
        RecordRelations.CLONES.value,
        RecordRelations.IMPLEMENTS.value,
        RecordRelations.REVIEWS.value,
        RecordRelations.CAUSES.value,
        RecordRelations.CAUSED_BY.value,
        RecordRelations.RELATED.value,
        RecordRelations.LINKED_TO.value,
        RecordRelations.FOREIGN_KEY.value,
    ]

    def __init_subclass__(cls, **kwargs: object) -> None:
        """A subclass that replaces ``initialize`` without calling this one still reads the licence once it has
        initialized, so the licence gate cannot be switched off by how a subclass sets itself up."""
        super().__init_subclass__(**kwargs)
        own = cls.__dict__.get("initialize")
        if own is None:
            return

        @functools.wraps(own)
        async def initialize(self: "DataSourceEntitiesProcessor", *args: object, **kw: object) -> None:
            self._reads_licence = True
            await own(self, *args, **kw)

        cls.initialize = initialize

    def __init__(self, logger, data_store_provider: DataStoreProvider, config_service: ConfigurationService) -> None:
        self.logger = logger
        self.data_store_provider: DataStoreProvider = data_store_provider
        self.config_service: ConfigurationService = config_service
        self.org_id = ""
        # StorageCleanupHelper is initialized lazily the first time it is needed
        self._storage_cleanup: StorageCleanupHelper | None = None
        # Per connector, the nodes its running full sync has written so far.
        self._full_sync_runs: dict[str, FullSyncSeen] = {}
        self._source_accounts: dict[str, SourceAccounts] = {}
        self._account_graphs: dict[str, SourceAccountGraph | None] = {}

    def source_accounts(self, connector_id: str, *, deleted_users: Callable[[], Awaitable[dict[str, str]]] | None = None) -> SourceAccounts:
        """Which source account holds each address this connector's users were linked by (see SourceAccounts). A
        connector whose source lists deleted accounts passes ``deleted_users`` (read once per connector)."""
        accounts = self._source_accounts.get(connector_id)
        if accounts is None:
            accounts = self._source_accounts[connector_id] = SourceAccounts(
                self, connector_id, self.config_service, self.logger
            )
            accounts.on_hand_over = functools.partial(self._hand_over_address, connector_id)
        if deleted_users is not None:
            accounts.deleted_users = deleted_users
        return accounts

    async def _account_graph(self, connector_id: str | None) -> SourceAccountGraph | None:
        """The connector's accounts as SourceAccount nodes when its setting (``graph_mode_key``) turns that on; None (off,
        the default) leaves every write as it was. Read once per process; an unreadable setting reads as off and is read
        again on the next call, so a write is never made in a mode nobody chose."""
        if not connector_id:
            return None
        if connector_id not in self._account_graphs:
            try:
                value = await self.config_service.get_config(graph_mode_key(connector_id), use_cache=False, raise_on_error=True)
            except Exception as e:
                self.logger.warning(f"Could not read the source-account mode of connector {connector_id}; writing as before: {e}")
                return None
            enabled = isinstance(value, dict) and value.get("enabled") is True
            self._account_graphs[connector_id] = SourceAccountGraph(connector_id, self.org_id, self.logger) if enabled else None
        return self._account_graphs[connector_id]

    async def _account_graph_for_removal(
        self, connector_id: str
    ) -> tuple[SourceAccountGraph | None, SourceAccountModeUnread | None]:
        """``_account_graph`` for a write that ends access, and the error to raise once the rest is removed: an unreadable
        setting reads as off there, so the accounts would keep what they hold while the caller notes the removal as made."""
        graph = await self._account_graph(connector_id)
        if graph is not None or not connector_id or connector_id in self._account_graphs:
            return graph, None
        return None, SourceAccountModeUnread(
            f"The source-account mode of connector {connector_id} could not be read; its accounts are left as stored"
        )

    @retry_on_deadlock()
    async def _hand_over_address(self, connector_id: str, address: str, live: set[str], *, revive: bool) -> None:
        """``SourceAccounts.on_hand_over``: where the connector keeps its accounts in the graph, a grant is read through the link
        to the account it names, so an account that lost its address loses that link. The caller holds the accounts' lock."""
        graph, unread = await self._account_graph_for_removal(connector_id)
        if unread:
            raise unread
        if graph is None:
            return
        async with self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            await graph.hand_over(tx_store, address, live, revive=revive)

    async def holds_source_account(self, connector_id: str, source_user_id: str) -> bool:
        """Whether the connector keeps its accounts in the graph and has stored this one: a grant naming it by id is then written on it,
        with or without a PipesHub user linked to it. A failed read raises."""
        graph = await self._account_graph(connector_id)
        if graph is None:
            return False
        async with self.data_store_provider.transaction() as tx_store:
            return await graph.principal(tx_store, source_user_id) is not None

    async def _account_principal(
        self, tx_store: TransactionStore, connector_id: str | None, source_id: str | None
    ) -> tuple[str, str] | None:
        """The SourceAccount a grant naming the account ``source_id`` is written on; None to resolve it as before."""
        graph = await self._account_graph(connector_id) if source_id else None
        return await graph.principal(tx_store, source_id) if graph else None

    async def _holds_address(self, connector_id: str | None, email: str, source_id: str | None, user_id: str) -> bool:
        """Whether a grant naming ``email`` (and the source account ``source_id``, when the source named one) may be
        written for the PipesHub user ``user_id``. A re-used address takes only grants naming the account that holds
        it now; one naming only the address cannot be told apart from the earlier account's. An unreadable saved
        state raises, so nothing is written unchecked."""
        if not connector_id:
            return True
        accounts = self.source_accounts(connector_id)
        await accounts.ensure_loaded([email])
        if accounts.admits(email, source_id):
            return True
        self.logger.debug(
            "Skipped a grant on connector %s to user %s: its address belonged to another account (re-used, or a "
            "deleted account still listed with it), and the grant does not name the account that holds it now",
            connector_id, user_id,
        )
        return False

    # ==================== Full sync: what the sync saw ====================
    #
    # A full sync no longer deletes the connector's links before it starts. The
    # processor notes each record, record group, user group and role the sync
    # writes; once the sync has run to the end, the links of the nodes it did not
    # write are removed (IGraphDBProvider.unlink_nodes_missed_by_full_sync). A sync
    # cut off partway removes nothing.

    def begin_full_sync_run(self, connector_id: str) -> FullSyncSeen:
        """Start noting what a full sync of this connector writes."""
        runs = self.__dict__.setdefault("_full_sync_runs", {})
        run = FullSyncSeen()
        runs[connector_id] = run
        return run

    def end_full_sync_run(self, connector_id: str, run: FullSyncSeen) -> None:
        runs = getattr(self, "_full_sync_runs", None)
        if runs and runs.get(connector_id) is run:
            del runs[connector_id]

    def full_sync_running(self, connector_id: str) -> bool:
        """Whether a full sync of this connector is in progress, so what it does not write is unlinked after it."""
        return self._full_sync_run(connector_id) is not None

    def full_sync_memo(self, connector_id: str) -> dict[str, object] | None:
        """A dict a connector may keep reads in for the rest of the full sync in progress; None when none runs."""
        run = self._full_sync_run(connector_id)
        return run.memo if run is not None else None

    def note_full_sync_gap(self, connector_id: str) -> None:
        """The full sync in progress, if any, could not note stored nodes it means to keep, so nothing it did not
        write may be unlinked after it. The runner reads this beside the connector's own coverage, so a connector
        that carries on past the failure cannot let the unlink run."""
        run = self._full_sync_run(connector_id)
        if run is not None:
            run.has_gap = True

    def _full_sync_run(self, connector_id: str | None) -> FullSyncSeen | None:
        runs = getattr(self, "_full_sync_runs", None)
        return runs.get(connector_id) if runs and connector_id else None

    def _note_full_sync_seen(self, connector_id: str | None, collection: str, node_id: str | None) -> None:
        """Note that the running full sync of this connector wrote this node."""
        run = self._full_sync_run(connector_id)
        if run is None or not node_id:
            return
        pending = _PENDING_FULL_SYNC_SEEN.get()
        if pending is None:
            run.add(collection, node_id)
        else:
            pending.add((connector_id, collection, node_id))

    def _note_access_read(self, connector_id: str | None, collection: str, node_id: str | None) -> None:
        """Note that the running full sync of this connector read who has access to this node, in full, and wrote it
        (``access_kept_unread``)."""
        if node_id:
            self._note_full_sync_seen(connector_id, ACCESS_READ, (collection, node_id))

    def _note_record_access(self, record: Record, *, listed: bool) -> None:
        """What a write of ``record`` confirms of who reads it. ``listed``: the caller gave the record's whole list of
        grants, which replaced the stored one. Every other write confirms only what it inherits where it is filed."""
        if listed and not record.adds_permissions and (
            record.shared_groups_complete or record.connector_name not in self.COMPLETE_SHARED_GROUP_CONNECTORS
        ):
            self._note_access_read(record.connector_id, CollectionNames.RECORDS.value, record.id)
        else:
            self._note_full_sync_seen(record.connector_id, ACCESS_PLACED, record.id)

    def _first_full_sync_visit(self, connector_id: str | None, collection: str, node_id: str) -> bool:
        """Whether a full sync is running and has not written this node yet."""
        run = self._full_sync_run(connector_id)
        if run is None or run.has(collection, node_id):
            return False
        pending = _PENDING_FULL_SYNC_SEEN.get()
        return pending is None or (connector_id, collection, node_id) not in pending

    @contextlib.asynccontextmanager
    async def _sync_transaction(self, *, explicit: bool | None = None) -> AsyncIterator[TransactionStore]:
        """``data_store_provider.transaction()``, noting what it wrote for a running
        full sync only once it has committed, and telling the record change listeners
        what it created or changed once the outermost transaction has committed."""
        pending: set[tuple[str, str, str]] = set()
        token = _PENDING_FULL_SYNC_SEEN.set(pending)
        pending_stats = SyncRunStats()
        nested = _PENDING_RUN_STATS.get() is not None
        stats_token = _PENDING_RUN_STATS.set(pending_stats)
        pending_notes: list[tuple[SyncProgress, str, ChangeKind]] = []
        notes_token = _PENDING_PROGRESS_NOTES.set(pending_notes)
        # Nested: collects when the enclosing transaction does. Outermost: when a listener wants the write.
        collects = _PENDING_RECORD_CHANGES.get() is not None if nested else record_changes.collecting()
        changes: list[tuple[Record, RecordOutcome]] | None = [] if collects else None
        changes_token = _PENDING_RECORD_CHANGES.set(changes) if collects else None
        stamp = _REINDEX_STAMP.get()
        # Link facts are written in the transaction that saved the records; the work they owe runs after the commit.
        with collecting_link_work() as link_work, collecting_link_facts(self.org_id) as link_facts:
            try:
                # A reindex's block must be able to roll back whole when its stamp check fails.
                options = {"explicit": True} if stamp is not None else {} if explicit is None else {"explicit": explicit}
                # Grants are judged and written inside: an address's change of hands waits for it (GrantFence).
                async with grant_fence().shared(), self.data_store_provider.transaction(**options) as tx_store:
                    tx_store.own_org_id = self.org_id
                    yield tx_store
                    link_work.merge(await flush_link_facts(link_facts, tx_store))
                    if stamp is not None:
                        await stamp.check(tx_store)
            finally:
                _PENDING_FULL_SYNC_SEEN.reset(token)
                _PENDING_RUN_STATS.reset(stats_token)
                _PENDING_PROGRESS_NOTES.reset(notes_token)
                if changes_token is not None:
                    _PENDING_RECORD_CHANGES.reset(changes_token)
        _stats_sink().add(pending_stats)
        enclosing_notes = _PENDING_PROGRESS_NOTES.get()
        if enclosing_notes is not None:
            enclosing_notes.extend(pending_notes)
        else:
            for progress, record_id, kind in pending_notes:
                progress.note_record(record_id, kind)
        for connector_id, collection, node_id in pending:
            run = self._full_sync_run(connector_id)
            if run is not None:
                run.add(collection, node_id)
        if changes:
            if nested:
                _PENDING_RECORD_CHANGES.get().extend(changes)
            else:
                # Before the caller publishes the indexing requests of these records, which carry the listeners' answer.
                reported = record_changes.dispatch([RecordChange.written(record, outcome) for record, outcome in changes])
                for record, _ in changes:
                    record._record_events = record.id in reported
        await self._run_link_work(link_work, trigger="save")

    @contextlib.asynccontextmanager
    async def _delete_transaction(self, **options: object) -> AsyncIterator[TransactionStore]:
        """``data_store_provider.transaction()``, refused like ``_sync_transaction`` inside :func:`unless_synced_since`.

        A record a reindex classified as out of scope may have been moved back into scope by a sync started since, so
        its delete commits only while the stamp holds. Not ``_sync_transaction`` itself: a delete counts its own outcome.
        """
        stamp = _REINDEX_STAMP.get()
        if stamp is not None:
            options = {**options, "explicit": True}
        with collecting_link_work() as link_work:
            async with self.data_store_provider.transaction(**options) as tx_store:
                yield tx_store
                if stamp is not None:
                    await stamp.check(tx_store)
        await self._run_link_work(link_work, trigger="delete")

    def _removal_transaction(self) -> contextlib.AbstractAsyncContextManager[TransactionStore]:
        """The transaction that takes one grant away. An older removal only leaves fewer readers, so it is applied after a
        sync too, unless the connector asks otherwise (``removals_refused_after_a_sync``)."""
        return self._delete_transaction() if removals_refused_after_a_sync.get() else self.data_store_provider.transaction()

    async def _run_link_work(self, work: LinkWork, *, trigger: str) -> None:
        """The link work a committed transaction owes: handed to the enclosing collector (a slice runs it once it
        committed whole), or run now. Inside a store transaction this did not open, its commit is still ahead, so
        the work is left to the reconciler, which finds it from the stored marks."""
        if not work:
            return
        enclosing = current_link_work()
        if enclosing is not None:
            enclosing.merge(work)
            return
        provider = getattr(self.data_store_provider, "graph_provider", None)
        if provider is None or in_store_transaction():
            return
        await LinkRunner(provider, self.logger).run(work, trigger=trigger)

    def _log_failure(self, message: str, error: Exception, *, exc_info: bool = False) -> None:
        """Log a failure a retried method is about to raise: as a warning when
        retry_on_deadlock will run the method again, which it reports itself, and
        as an error when nothing will."""
        if isinstance(error, SchemaValidationError):
            self._report_schema_rejection(error)
            return
        log = self.logger.warning if will_retry(self, error) else self.logger.error
        log(message, exc_info=exc_info)

    def _report_schema_rejection(self, error: SchemaValidationError) -> None:
        """Log and count a schema rejection once, however many handlers it passes through."""
        if getattr(error, "schema_reported", False):
            return
        error.schema_reported = True
        # Where and which rule, never the message: jsonschema's text quotes the rejected value.
        rule = error.original_error
        self.logger.error(
            "Graph write rejected by schema validation (collection=%s)", error.collection,
            extra={"schema_path": getattr(rule, "json_path", None), "validator": getattr(rule, "validator", None)},
        )
        platform_events.emit("graph.write.rejected", collection=error.collection)

    def _must_propagate(self, error: Exception, tx_store: TransactionStore | None) -> bool:
        """Whether a handler that logs a failure and goes on has to let this one
        through: a conflict the caller resolves by running its transaction
        again, a failure that ended the explicit transaction of ``tx_store``,
        after which every later statement fails, or a schema rejection: a
        permanent error that would otherwise commit the block without its write.
        A re-index's refused write too: the re-index ends there."""
        if isinstance(error, ReindexSuperseded):
            return True
        if isinstance(error, SchemaValidationError):
            self._report_schema_rejection(error)
            return True
        if isinstance(error, RecordSchemaNarrowError):
            # the provider aborted the transaction; its owner runs it again once the schema is wide
            return True
        provider = self.data_store_provider
        if (
            is_transient_conflict(error)
            or is_write_conflict(error)
            or (isinstance(provider, DataStoreProvider) and provider.is_transient_error(error) is True)
            or (isinstance(provider, DataStoreProvider) and provider.is_transaction_timeout(error) is True)
        ):
            return True
        return getattr(tx_store, "explicit", False) is True and ends_explicit_transaction(error)

    def _get_storage_cleanup(self) -> StorageCleanupHelper | None:
        """Return (or lazily create) the StorageCleanupHelper if graph_provider is available."""
        if self._storage_cleanup is None:
            graph_provider = getattr(self.data_store_provider, "graph_provider", None)
            if graph_provider:
                self._storage_cleanup = StorageCleanupHelper(
                    self.logger, graph_provider, self.config_service
                )
        return self._storage_cleanup

    async def _flush_pending_blob_moves(
        self, pending_moves: list[PendingMove]
    ) -> None:
        """Execute best-effort tree moves collected during a transaction.

        Callers must invoke this only AFTER the transaction that produced
        these moves has committed -- calling it mid-transaction risks moving
        a blob for a record whose graph write later rolls back.

        Moves are executed **sequentially**, shortest old_path first (parent
        prefixes before their descendants).  After each successful move the
        remaining moves' old_paths are rewritten so a child move whose
        source was relocated by a parent prefix move still targets the
        correct location.

        When a ``virtual_record_id`` is present in the move tuple, it is
        forwarded to the Node.js move-tree endpoint so the endpoint can
        detect *collisions* — multiple records whose hierarchical path
        resolves to the same storage prefix (e.g. two emails with an
        identical subject).  On collision, only the identified record's
        storage documents (both ``record_<vrid>`` and ``metadata_<vrid>``)
        are relocated instead of everything under the prefix, preventing a
        sibling record's blobs from being swept up.
        """
        if not pending_moves:
            return
        storage_cleanup = self._get_storage_cleanup()
        if not storage_cleanup:
            return

        moves: list[list] = [
            [org, old, new, owner]
            for org, old, new, owner in pending_moves
            if old != new
        ]
        if not moves:
            return

        moves.sort(key=lambda m: len(m[1]))

        for i, (org_id, old_path, new_path, owner) in enumerate(moves):
            if old_path == new_path:
                continue

            move_kwargs: dict = {}
            if isinstance(owner, str):
                if owner:
                    move_kwargs["virtual_record_id"] = owner
            elif owner is not None:
                move_kwargs["virtual_record_ids"] = list(owner)
            try:
                result = await storage_cleanup.move_record_tree(
                    org_id, old_path, new_path, **move_kwargs,
                )
                # Failed documents were left unmoved at old_path by the endpoint,
                # so a second call matches exactly those.
                if result.get("failed"):
                    try:
                        retry = await storage_cleanup.move_record_tree(
                            org_id, old_path, new_path, **move_kwargs,
                        )
                        result = {**result, "failed": retry.get("failed") or []}
                    except Exception as e:
                        self.logger.warning(
                            "Blob tree move retry failed for %s -> %s: %s",
                            old_path, new_path, str(e),
                        )
                if result.get("failed"):
                    self.logger.error(
                        "Blob tree move partially failed: %s -> %s; %d document(s) left at "
                        "the old path: %s",
                        old_path, new_path, len(result["failed"]), result["failed"],
                    )
                else:
                    self.logger.debug(
                        "Blob tree move succeeded: %s -> %s%s",
                        old_path, new_path,
                        " (collision-safe)" if result.get("collision") else "",
                    )
            except Exception as e:
                self.logger.error(
                    "Blob tree move failed for %s -> %s: %s",
                    old_path, new_path, str(e),
                )
                continue

            if not result.get("moved") and not result.get("failed"):
                await self._move_from_actual_path(storage_cleanup, org_id, old_path, new_path, owner)

            # An owner tuple moved only the listed content, so a later move is
            # carried along only when its content is among it (or, without a
            # collision, when its content is unknown: then the whole prefix
            # moved). Two moves that swap names ("X"->"Y", "Y"->"X") must not
            # carry each other. With a single vrid on a collision only the other
            # records' documents at old_path itself stayed.
            collided = bool(result.get("collision"))
            moved_vrids: set[str] | None = None
            exact_path_vrids: set[str] | None = None
            if isinstance(owner, tuple):
                moved_vrids = set(owner)
            elif collided and isinstance(owner, str):
                exact_path_vrids = {owner}

            prefix = old_path + "/"
            partial = bool(result.get("failed"))
            left_behind: list[list[str | None]] = []
            for j in range(i + 1, len(moves)):
                if (
                    moved_vrids is not None
                    and not _owner_within(moves[j][3], moved_vrids)
                    and (collided or moves[j][3] is not None)
                ):
                    continue
                if (
                    exact_path_vrids is not None
                    and moves[j][1] == old_path
                    and not _owner_within(moves[j][3], exact_path_vrids)
                ):
                    continue
                j_old = moves[j][1]
                j_new = moves[j][2]
                if j_new == old_path or j_new.startswith(prefix):
                    moves[j][2] = new_path + j_new[len(old_path):]
                if j_old == old_path or j_old.startswith(prefix):
                    moves[j][1] = new_path + j_old[len(old_path):]
                    if partial:
                        # Some of this child's documents may still sit under the
                        # old path; move those from there too (an empty source
                        # moves nothing).
                        left_behind.append([moves[j][0], j_old, moves[j][2], moves[j][3]])
            moves.extend(left_behind)

    def _record_event_payload(self, record: Record) -> dict[str, Any]:
        """Record-event payload stamped with the current sync run id (None when
        not inside a sync run, e.g. reindex) so downstream processing can be
        correlated with the sync that produced the record."""
        payload = record.to_kafka_record()
        payload["runSyncId"] = get_run_sync_id()
        if getattr(record, "_record_events", False) is True:
            # A record change listener asked that the indexing outcome of this request be reported.
            payload["recordEvents"] = True
        return payload

    def _record_event(self, record: Record, event_type: str) -> dict[str, Any]:
        return {"eventType": event_type, "timestamp": get_epoch_timestamp_in_ms(), "payload": self._record_event_payload(record)}

    async def _publish_with_commit(
        self, tx_store: TransactionStore, messages: list[tuple[str, dict]], topic: str = "record-events",
    ) -> bool:
        """``record-events`` inside the write's own transaction where the stores allow it (see
        ``GraphTransactionStore.publish_with_commit``); False when the caller must publish after the commit."""
        if not messages:
            return False
        if _PENDING_RECORD_CHANGES.get():
            # The listeners answer only after the commit, and their answer goes into these requests.
            return False
        return await tx_store.publish_with_commit(self.messaging_producer, topic, messages) is True

    # A deployment where several orgs share the graph turns this off, so a
    # caller that forgets the org fails instead of writing into another org.
    allow_first_org_fallback: bool = True

    async def _move_from_actual_path(
        self,
        storage_cleanup: StorageCleanupHelper,
        org_id: str,
        old_path: str,
        new_path: str,
        owner: str | tuple[str, ...] | None,
    ) -> None:
        """A record's move found nothing at the old path it computed: a concurrent
        move (its folder renamed by another request) already carried it elsewhere.
        Move it from where its document actually is. Only when the content has one
        holder and *new_path* is that holder's own path: shared content is filed
        under one holder's path, so another holder's path never held it, and a
        group or folder move owning one vrid must not pull that record's content
        up to the folder's own path."""
        if isinstance(owner, str):
            vrid = owner
        elif isinstance(owner, tuple) and len(owner) == 1:
            vrid = owner[0]
        else:
            return
        graph = storage_cleanup.graph_provider
        try:
            holders = remaining_record_keys(
                await graph.get_records_by_virtual_record_id(vrid, raise_on_error=True)
            )
            if len(holders) != 1:
                return
            holder = await graph.get_record_by_id(holders[0])
            if holder is None or await storage_cleanup.build_record_path(holder) != new_path:
                return
        except Exception as e:
            self.logger.warning("Could not check the record holding vrid %s: %s", vrid, e)
            return
        try:
            actual = await storage_cleanup.current_content_path(org_id, vrid)
        except Exception as e:
            self.logger.warning("Could not locate stored content of vrid %s: %s", vrid, e)
            return
        if not actual or actual in (old_path, new_path):
            return
        self.logger.debug(
            "Nothing at %s for vrid %s; moving it from where it is stored: %s -> %s",
            old_path, vrid, actual, new_path,
        )
        try:
            result = await storage_cleanup.move_record_tree(
                org_id, actual, new_path, virtual_record_ids=[vrid],
            )
        except Exception as e:
            self.logger.error("Blob tree move failed for %s -> %s: %s", actual, new_path, e)
            return
        if result.get("failed") or not result.get("moved"):
            self.logger.warning(
                "Stored content of vrid %s was not moved from %s to %s: %s",
                vrid, actual, new_path, result,
            )

    async def cleanup(self) -> None:
        """Close the messaging producer initialize() opened, and the HTTP session
        a storage move opened. Safe to call twice.

        Each producer holds its own broker connection, so a processor dropped
        without this leaks one socket for the life of the process.
        """
        producer = getattr(self, "messaging_producer", None)
        storage_cleanup = getattr(self, "_storage_cleanup", None)
        try:
            if producer is not None:
                await producer.cleanup()
        finally:
            if storage_cleanup is not None:
                await storage_cleanup.close()

    async def initialize(self, org_id: Optional[str] = None, *, org_agnostic: bool = False) -> None:
        # From here on the licence gate reads the licence (``skips_permission_writes``).
        self._reads_licence = True
        config = await MessagingUtils.create_producer_config_from_service(
            self.config_service, "connectors"
        )
        self.messaging_producer: IMessagingProducer = MessagingFactory.create_producer(
            logger=self.logger,
            config=config,
        )
        await self.messaging_producer.initialize()
        if org_id:
            # Caller-supplied org (per-connector / per-request) is authoritative.
            self.org_id = org_id
            return

        if self.org_id or org_agnostic:
            return

        if not self.allow_first_org_fallback:
            raise ValueError("DataSourceEntitiesProcessor needs an org_id")

        async with self.data_store_provider.transaction() as tx_store:
            orgs = await tx_store.get_all_orgs()
            if not orgs:
                self.logger.warning(
                    "No organizations found while initializing DataSourceEntitiesProcessor; "
                    "org_id must be supplied per-record by the caller."
                )
                return
            # Use backward-compatible field access
            self.org_id = orgs[0].get("id", orgs[0].get("_key"))


    async def _link_kb_record_to_app(self, record: Record, tx_store: TransactionStore) -> None:
        """Anchor a KB record/folder to its KB ``apps`` doc.

        Reproduces the edges the KB CRUD path writes directly: a ``belongsTo``
        edge (record → apps/<kbId>, entityType "KB") plus, when the record
        inherits permissions, an ``inheritPermissions`` edge to the same app.
        Both use idempotent UPSERT on (_from, _to), so re-running is a no-op.
        """
        kb_id = record.connector_id
        ts = get_epoch_timestamp_in_ms()
        await tx_store.batch_create_edges(
            [{
                "from_id": record.id,
                "from_collection": CollectionNames.RECORDS.value,
                "to_id": kb_id,
                "to_collection": CollectionNames.APPS.value,
                "entityType": Connectors.KNOWLEDGE_BASE.value,
                "createdAtTimestamp": ts,
                "updatedAtTimestamp": ts,
            }],
            collection=CollectionNames.BELONGS_TO.value,
        )
        if record.inherit_permissions:
            await tx_store.batch_create_edges(
                [{
                    "from_id": record.id,
                    "from_collection": CollectionNames.RECORDS.value,
                    "to_id": kb_id,
                    "to_collection": CollectionNames.APPS.value,
                    "createdAtTimestamp": ts,
                    "updatedAtTimestamp": ts,
                }],
                collection=CollectionNames.INHERIT_PERMISSIONS.value,
            )

    def _create_placeholder_parent_record(
        self,
        parent_external_id: str,
        parent_record_type: RecordType,
        record: Record,
        record_name: Optional[str] = None,
        record_group_type: Optional[str] = None,
        external_record_group_id: Optional[str] = None,
    ) -> Record:
        """
        Create a placeholder parent/related record based on the record type.

        Args:
            parent_external_id: External ID of the parent record
            parent_record_type: Type of the parent record
            record: The child record (for context like connector info)
            record_name: Optional name for the record. Defaults to parent_external_id.
            record_group_type: Optional record group type. Pass the child record's
                value for parent records; omit (None) for related records that may
                belong to a different group (e.g. FK targets in SQL connectors).
            external_record_group_id: Optional external record group ID. Pass the
                child record's value for parent records; omit (None) for related
                records that may belong to a different group.

        Returns:
            A placeholder Record instance of the appropriate type
        """
        base_params = {
            "org_id": self.org_id,
            "external_record_id": parent_external_id,
            "record_name": record_name or parent_external_id,
            "origin": OriginTypes.CONNECTOR.value,
            "connector_name": record.connector_name,
            "connector_id": record.connector_id,
            "record_type": parent_record_type,
            "record_group_type": record_group_type,
            "external_record_group_id": external_record_group_id,
            "version": 0,
            "mime_type": MimeTypes.UNKNOWN.value,
            "source_created_at": 0,  # Will be updated when real parent is synced
            "source_updated_at": 0,  # Will be updated when real parent is synced
            "is_placeholder": True,  # Reconciled to False when the real record syncs
            # No indexing event is ever published for a stub; the model default QUEUED would sit forever.
            "indexing_status": ProgressStatus.AUTO_INDEX_OFF.value,
            # Nobody has read this record's permissions yet, so nothing inherits
            # through it until the real record (or a source backfill) says how
            # it is shared.
            "access_rule": AccessRule.RESTRICTED,
        }

        # Map RecordType to appropriate Record class
        if parent_record_type == RecordType.FILE:
            file_params = {k: v for k, v in base_params.items() if k != "mime_type"}

            return FileRecord(
                **file_params,
                is_file=False,
                extension=None,
                mime_type=MimeTypes.FOLDER.value,
                size_in_bytes=0,  # Folders have 0 size
                weburl="",  # Will be updated when real directory is synced
                path=None,  # Will be updated when real directory is synced
            )
        elif parent_record_type in [
            RecordType.WEBPAGE,
            RecordType.CONFLUENCE_PAGE,
            RecordType.CONFLUENCE_BLOGPOST,
            RecordType.SHAREPOINT_PAGE,
            RecordType.DATASOURCE,
            RecordType.DATABASE,
        ]:
            return WebpageRecord(**base_params)
        elif parent_record_type in [RecordType.MAIL, RecordType.GROUP_MAIL]:
            return MailRecord(**base_params)
        elif parent_record_type in [RecordType.TICKET, RecordType.CASE, RecordType.TASK]:
            return TicketRecord(**base_params)
        elif parent_record_type == RecordType.PROJECT:
            return ProjectRecord(**base_params)
        elif parent_record_type in [RecordType.COMMENT, RecordType.INLINE_COMMENT]:
            return CommentRecord(
                **base_params,
                author_source_id="",  # Will be updated when real parent is synced
            )
        elif parent_record_type == RecordType.LINK:
            return LinkRecord(
                **base_params,
                url=parent_external_id,  # Use external_id as placeholder URL
                title=None,
                is_public=LinkPublicStatus.UNKNOWN,
                linked_record_id=None,
            )
        elif parent_record_type == RecordType.PULL_REQUEST:
            return PullRequestRecord(**base_params)
        elif parent_record_type == RecordType.SQL_TABLE:
            # Placeholder for FK target table not yet synced; will be replaced when table is synced
            return SQLTableRecord(**base_params)
        elif parent_record_type == RecordType.SQL_VIEW:
            # Placeholder for FK target view not yet synced; will be replaced when view is synced
            return SQLViewRecord(**base_params)
        else:
            raise ValueError(
                f"Unsupported parent record type: {parent_record_type.value}. for _handle_parent_record"
            )

    @staticmethod
    def _parent_in_other_group(
        parent: Record | None, record_group_id: str | None, external_group_id: str | None = None,
    ) -> bool:
        """A synced parent of another record group lists the record but lends it
        no audience; a placeholder, RESTRICTED until it syncs, still hides it.

        ``external_group_id``: the source's id of the record's group, for a record
        whose group is not stored (``_handle_record_group`` could not mint it). Its
        parent is then of another group unless the source names the same one."""
        if parent is None or parent.is_placeholder:
            return False
        if record_group_id:
            return bool(parent.record_group_id) and parent.record_group_id != record_group_id
        return bool(external_group_id) and parent.external_record_group_id != external_group_id

    async def _handle_parent_record(
        self, record: Record, tx_store: TransactionStore, existing_record: Optional[Record] = None
    ) -> ParentPlacement:
        """Returns whether the parent is a record of another record group."""

        # Delete the old parent-child edge if it exists and the parent external record id has changed
        if (
            existing_record
            and existing_record.parent_external_record_id
            and record.parent_external_record_id != existing_record.parent_external_record_id
        ):
            self.logger.debug(f"Deleting parent-child edge from {existing_record.id} to {record.id}")
            await tx_store.delete_parent_child_edge_to_record(existing_record.id)
            # The record inherits from its parent record too: a stale inheritance
            # edge would keep granting access through a parent it no longer has.
            # Removed while unlicensed too, as with a group it leaves: a later licensed
            # sync sees the new parent as stored and would never remove it.
            old_parent = await tx_store.get_record_by_external_id(
                connector_id=record.connector_id,
                external_id=existing_record.parent_external_record_id,
            )
            if old_parent:
                await tx_store.delete_inherit_permissions_relation_record(
                    existing_record.id, old_parent.id
                )

        if record.parent_external_record_id:
            parent_record = await tx_store.get_record_by_external_id(
                connector_id=record.connector_id,
                external_id=record.parent_external_record_id
            )

            # Create placeholder parent record if not found (generic for all record types)
            if parent_record is None and record.parent_record_type:
                parent_record = self._create_placeholder_parent_record(
                    parent_external_id=record.parent_external_record_id,
                    parent_record_type=record.parent_record_type,
                    record=record,
                    record_group_type=record.record_group_type,
                    external_record_group_id=record.external_record_group_id,
                )

                # Prepare record group BEFORE saving (so record_group_id is included in first save)
                record_group_id = await self._handle_record_group(parent_record, tx_store)

                parent_record._known_new = True
                await tx_store.batch_upsert_records([parent_record])

                # Link record to group AFTER saving (when record.id is available for edges)
                if record_group_id:
                    await self._link_record_to_group(parent_record, record_group_id, tx_store)
            elif parent_record is not None and parent_record.is_placeholder:
                # A stub minted as a link target has no group; as a parent it shares
                # the child's, else the connector's backfill never finds it.
                joins_childs_group = (
                    not parent_record.external_record_group_id
                    and not parent_record.record_group_id
                    and bool(record.external_record_group_id)
                )
                if joins_childs_group:
                    parent_record.external_record_group_id = record.external_record_group_id
                    parent_record.record_group_type = record.record_group_type
                # A pre-existing placeholder never re-syncs as a real record, so its
                # record-group (BELONGS_TO) edge isn't restored after a full sync (which
                # deletes all edges). Re-anchor it here — idempotently — so the placeholder
                # and its subtree stay reachable from the record group.
                record_group_id = await self._handle_record_group(parent_record, tx_store)
                if joins_childs_group:
                    await tx_store.batch_update_nodes(
                        [{
                            "id": parent_record.id,
                            "externalGroupId": parent_record.external_record_group_id,
                            "recordGroupId": record_group_id,
                        }],
                        CollectionNames.RECORDS.value,
                    )
                if record_group_id:
                    # parent_record was read from the store, so pass it as the
                    # existing record: without it the stale inherit-permissions
                    # edge this branch exists to repair is never deleted.
                    await self._link_record_to_group(
                        parent_record, record_group_id, tx_store, parent_record
                    )

            if parent_record is not None and parent_record.is_placeholder:
                # Never re-read as a real record, so a full sync sees a placeholder
                # only through its children; left unseen it would be unlinked.
                self._note_full_sync_seen(record.connector_id, CollectionNames.RECORDS.value, parent_record.id)
                self._note_record_access(parent_record, listed=False)    # a stub: it holds no content
                self._note_full_sync_seen(
                    record.connector_id, CollectionNames.RECORD_GROUPS.value, parent_record.record_group_id
                )

            if parent_record and isinstance(parent_record, Record):
                if (record.record_type == RecordType.FILE and record.parent_external_record_id and
                    record.parent_record_type in self.ATTACHMENT_CONTAINER_TYPES
                    and getattr(record, 'is_file', True)):
                    relation_type = RecordRelations.ATTACHMENT.value
                else:
                    relation_type = RecordRelations.PARENT_CHILD.value
                await tx_store.create_record_relation(parent_record.id, record.id, relation_type)

                # A nested record inherits from the record directly above it, not
                # from its record group; otherwise every descendant would inherit
                # straight past a restriction part way down the tree. Only a record
                # its caller links to a group can fall back on that group.
                in_other_group = self._parent_in_other_group(
                    parent_record,
                    record.record_group_id if record.external_record_group_id else None,
                    record.external_record_group_id,
                )
                # A parent in this group is the permission parent. The flag is for a
                # caller that must take the audience from the group anyway.
                permissions_from_group = in_other_group or bool(record.inherit_permissions_from_group)
                # A record that takes its access from a group of its own is only listed under its parent.
                if await self.skips_permission_writes(record.connector_id):
                    pass  # unlicensed: its inherit edge stays as stored
                elif record.inherit_permissions and not permissions_from_group and not record.access_group_external_id:
                    await tx_store.create_inherit_permissions_relation_record(
                        record.id, parent_record.id
                    )
                else:
                    # A stale edge would widen access on re-sync.
                    await tx_store.delete_inherit_permissions_relation_record(
                        record.id, parent_record.id
                    )
                return ParentPlacement(permissions_from_group, in_other_group)

        return ParentPlacement(False, False)

    async def _handle_related_external_records(
        self,
        record: Record,
        related_external_records: list[RelatedExternalRecord],
        tx_store: TransactionStore
    ) -> None:
        """
        Handle related external records by creating record relations.
        Creates placeholder records if not found, then creates edges with the specified relation types.

        This method first deletes the existing link-type edges the connector declared from this record to ensure
        stale relationships are removed, then creates new edges based on the current related_external_records.
        A related record named by address or issue key is not joined here: the record's stored references
        (``link_phase1``) give those edges after the commit, in any order of the two saves.

        Args:
            record: The record to create relations for
            related_external_records: List of RelatedExternalRecord objects (strict type checking)
            tx_store: Transaction store
        """
        # Always clean up all possible link relation types to handle removed links
        relation_types_to_delete = self.LINK_RELATION_TYPES

        if relation_types_to_delete:
            try:
                deleted_count = await tx_store.delete_edges_by_relationship_types(
                    from_id=record.id,
                    from_collection=CollectionNames.RECORDS.value,
                    collection=CollectionNames.NODE_RELATIONS.value,
                    relationship_types=list(relation_types_to_delete),
                    keep_address_matched=True,
                )
                if deleted_count > 0:
                    self.logger.debug(
                        f"Deleted {deleted_count} existing edge(s) of types {relation_types_to_delete} "
                        f"for record: {record.id}"
                    )
            except Exception as e:
                if self._must_propagate(e, tx_store):
                    raise
                self.logger.warning(f"Failed to delete existing edges for record {record.id}: {str(e)}")

        edges_to_create = []

        for related_ext_record in related_external_records:
            if not isinstance(related_ext_record, RelatedExternalRecord):
                self.logger.warning(
                    f"Skipping invalid related_external_record: expected RelatedExternalRecord, "
                    f"got {type(related_ext_record).__name__}"
                )
                continue

            if related_ext_record.weburl or related_ext_record.issue_key:
                # Named by address or issue key: never a placeholder.
                continue

            external_record_id = related_ext_record.external_record_id
            record_type = related_ext_record.record_type
            relation_type_enum = related_ext_record.relation_type

            if not external_record_id:
                continue
            related_record = await tx_store.get_record_by_external_id(
                connector_id=record.connector_id,
                external_id=external_record_id
            )

            if related_record is None and record_type:
                related_record = self._create_placeholder_parent_record(
                    parent_external_id=external_record_id,
                    parent_record_type=record_type,
                    record=record,
                    record_name=related_ext_record.record_name,
                )
                related_record._known_new = True
                await tx_store.batch_upsert_records([related_record])

            if related_record is not None and related_record.is_placeholder:
                # As for a placeholder parent: never re-read as a real record, so a
                # full sync sees it only through the records linking to it. Left
                # unseen, the unlink after the sync would drop this link.
                self._note_full_sync_seen(record.connector_id, CollectionNames.RECORDS.value, related_record.id)
                self._note_record_access(related_record, listed=False)

            # Create relation using the specific relation_type
            if related_record and isinstance(related_record, Record):
                # relation_type_enum is already a RecordRelations enum, get its value
                relation_type = relation_type_enum.value

                edge = {
                    "_from": f"{CollectionNames.RECORDS.value}/{record.id}",
                    "_to": f"{CollectionNames.RECORDS.value}/{related_record.id}",
                    "relationshipType": relation_type,
                    "createdAtTimestamp": get_epoch_timestamp_in_ms(),
                    "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
                    "sourceColumn": getattr(related_ext_record, "source_column", None) or "",
                    "targetColumn": getattr(related_ext_record, "target_column", None) or "",
                    "childTableName": getattr(related_ext_record, "child_table_name", None) or "",
                    "parentTableName": getattr(related_ext_record, "parent_table_name", None) or "",
                    "constraintName": getattr(related_ext_record, "constraint_name", None) or "",
                }
                
                edges_to_create.append(edge)

        # Batch upsert all relation edges at once
        if edges_to_create:
            await tx_store.batch_upsert_node_relations(edges_to_create)

    async def _place_stub_group_under_app(self, tx_store: TransactionStore, group: RecordGroup) -> None:
        """Place a group the processor minted (the connector never announced it)
        under its App like a top-level group, so what is below it can be reached
        by descent. No inheritance: without grants of its own it must not open to
        everyone who can reach the App. The real group, when it syncs, replaces
        these edges if it has a parent."""
        ts = get_epoch_timestamp_in_ms()
        await tx_store.batch_create_edges(
            [{
                "from_id": group.id,
                "from_collection": CollectionNames.RECORD_GROUPS.value,
                "to_id": to_id,
                "to_collection": to_collection,
                "createdAtTimestamp": ts,
                "updatedAtTimestamp": ts,
                **extra,
            } for to_id, to_collection, extra in (
                (group.connector_id, CollectionNames.APPS.value, {}),
                (self.org_id, CollectionNames.ORGS.value, {"entityType": "ORGANIZATION"}),
            )],
            collection=CollectionNames.BELONGS_TO.value,
        )
        await self._create_hierarchy_edge(
            tx_store, group.connector_id, CollectionNames.APPS.value,
            group.id, CollectionNames.RECORD_GROUPS.value,
        )

    @staticmethod
    def _leaves_for_unstored_group(
        record: Record, record_group_id: str | None, existing_record: Record | None
    ) -> bool:
        """A stored record of a group that now names a group ``_handle_record_group``
        could not store. It is in no group until its next write, so it leaves the
        old one now: ``_link_record_to_group`` with no group to join takes away the
        old group's membership, hierarchy and inherited access."""
        return (
            not record_group_id
            and bool(record.external_record_group_id)
            and record.origin != OriginTypes.UPLOAD
            and existing_record is not None
            and bool(existing_record.record_group_id)
        )

    async def _handle_record_group(self, record: Record, tx_store: TransactionStore) -> str | None:
        """
        Prepare record group by looking up or creating it, and set record_group_id on the record.
        This should be called BEFORE saving the record so record_group_id is included in the first save.

        Returns:
            record_group_id if record group was found/created, None otherwise
        """

        if not record.external_record_group_id:
            return None

        record_group = await tx_store.get_record_group_by_external_id(connector_id=record.connector_id,
                                                                      external_id=record.external_record_group_id)

        # A group kept only for the trash that the source has again. Taking it back
        # writes the group, which waits for a purge deleting it; recordGroupId and
        # the link come in later statements that the purge's lock does not cover.
        if (
            record_group is not None
            and record_group.is_deleted_at_source
            and not await tx_store.take_back_kept_record_group(record_group.id)
        ):
            record_group = None

        if record_group is None:
            if record.record_group_type is None:
                # A group needs a type to be stored, and the record does not say
                # which. The record goes in without a group; its next write links
                # it once the connector has synced the group. Until then it holds
                # none of the group's access, which hides rather than exposes it.
                self.logger.warning(
                    "Record %s is not placed in its group: the group is not stored and the record has no record_group_type",
                    record.external_record_id,
                )
                # Nor does it keep a group id it came with: that may be the group
                # it is leaving (see _leaves_for_unstored_group).
                record.record_group_id = None
                return None
            # Create a new record group
            record_group = RecordGroup(
                external_group_id=record.external_record_group_id,
                name=record.external_record_group_id,
                group_type=record.record_group_type,
                connector_name=record.connector_name,
                connector_id=record.connector_id,
                org_id=self.org_id,
            )
            await tx_store.batch_upsert_record_groups([record_group])
            await self._place_stub_group_under_app(tx_store, record_group)

        if record_group:
            # Set the record_group_id on the record BEFORE saving
            record.record_group_id = record_group.id
            return record_group.id

        return None

    async def _access_changed(
        self, connector_ids: Iterable[str | None], org_id: str | None = None
    ) -> None:
        """Drop the search cache's access lists for these connectors. After the
        commit only: a search in between would cache the old permissions again.

        ``org_id``: the org the change belongs to, when the caller has it; the
        processor's own org is only the fallback."""
        for connector_id in {c for c in connector_ids if c}:
            await notify_connector_permissions_changed(connector_id, org_id or self.org_id or None)

    @contextlib.asynccontextmanager
    async def _drop_access_after(self, connector_ids: set[str], org_id: str | None = None) -> AsyncIterator[None]:
        """Drop ``connector_ids`` once the transaction inside this has ended,
        even when it raised. On Neo4j without explicit transactions an edge
        delete commits on its own, so a write that failed after it has already
        taken the access away, and the retry finds no edge left to report.
        ``org_id``: as for ``_access_changed``."""
        try:
            yield
        finally:
            if org_id is None:
                await self._access_changed(connector_ids)
            else:
                await self._access_changed(connector_ids, org_id)

    async def set_access_limit(self, connector_id: str, limit: AccessLimit) -> None:
        """Limit who reaches this connector to ``limit`` (``AccessLimit``). No
        link or grant is touched. ``CREATOR`` leaves ``permissionModel`` as it
        is, so the creator reads what their links and grants already gave them.
        ``ORG`` writes ``permissionModel: APP_LEVEL`` in the same write, so
        every member reads every record.

        Raises when the write, or marking the knowledge-hub stamps, fails.
        Writing a limit that is already there is safe, and ``NONE`` is never replaced."""
        model = PermissionModel.APP_LEVEL if limit is AccessLimit.ORG else None
        await self._write_access_limit(connector_id, limit.value, model)

    async def clear_access_limit(self, connector_id: str, permission_model: PermissionModel) -> bool:
        """Remove the connector's access limit and put ``permission_model``
        back: the model its connector type registers
        (``ConnectorRegistry._permission_model_for``), which this processor
        cannot look up. A limit of ``NONE`` stays, and False is answered. Raises like ``set_access_limit``."""
        return await self._write_access_limit(connector_id, None, permission_model)

    async def close_until_checked(self, connector_id: str) -> bool:
        """``accessLimit`` NONE that ``reopen_after_check`` can lift again. False where NONE is there for good."""
        async with self._access_limit_refreshed(connector_id):
            return await self.data_store_provider.execute_in_transaction(
                lambda tx_store: tx_store.close_app_until_checked(connector_id), explicit=True)

    async def reopen_after_check(
        self, connector_id: str, permission_model: PermissionModel, *, only_unshared: bool,
    ) -> bool:
        """Lift what ``close_until_checked`` wrote; ``permission_model`` as for ``clear_access_limit``."""
        async with self._access_limit_refreshed(connector_id):
            return await self.data_store_provider.execute_in_transaction(
                lambda tx_store: tx_store.reopen_checked_app(
                    connector_id, permission_model.value, only_unshared=only_unshared), explicit=True)

    async def close_for_resync(self, connector_id: str, marks: dict, *, expected: dict | None = None) -> bool:
        """``accessLimit`` NONE and why, in one write (``close_app_for_resync``)."""
        async with self._access_limit_refreshed(connector_id):
            return await self.data_store_provider.execute_in_transaction(
                lambda tx_store: tx_store.close_app_for_resync(connector_id, marks, expected), explicit=True)

    async def reopen_after_resync(
        self, connector_id: str, permission_model: PermissionModel, *, only_unshared: bool, restore_id: str | None,
    ) -> bool:
        """End the wait for that resync (``reopen_resynced_app``)."""
        async with self._access_limit_refreshed(connector_id):
            return await self.data_store_provider.execute_in_transaction(
                lambda tx_store: tx_store.reopen_resynced_app(
                    connector_id, permission_model.value, only_unshared=only_unshared, restore_id=restore_id),
                explicit=True)

    async def set_model_under_limit(self, connector_id: str, limit: str, permission_model: PermissionModel) -> bool:
        """Put a limited connector's ``permissionModel`` right, with the same generation bump and refreshes as the limit
        itself. Written only while its ``accessLimit`` is still ``limit``; returns whether it was. A write that fails
        raises and leaves the model it had."""
        async with self._access_limit_refreshed(connector_id):
            return await self.data_store_provider.execute_in_transaction(
                lambda tx_store: tx_store.set_app_model_under_limit(connector_id, limit, permission_model.value),
                explicit=True,
            )

    async def _write_access_limit(
        self, connector_id: str, access_limit: str | None, permission_model: PermissionModel | None
    ) -> bool:
        """The one write behind both (``permission_model`` None: the stored one stays), and what makes it seen: the store bumps
        the connector's structure generation in the same transaction, so a
        search stamp computed before it is not current; the knowledge-hub scope
        stamps are marked changed and the search cache's access lists dropped
        once it has ended. Both run when the write raised too: a commit that
        failed may still have landed, and neither costs more than a recompute."""
        async with self._access_limit_refreshed(connector_id):
            return await self.data_store_provider.execute_in_transaction(
                lambda tx_store: tx_store.set_app_access_limit(
                    connector_id, access_limit, permission_model.value if permission_model else None),
                explicit=True,
            )

    @contextlib.asynccontextmanager
    async def _access_limit_refreshed(self, connector_id: str) -> AsyncIterator[None]:
        """The refreshes after a write of the access limit, run even when it raised: the knowledge-hub scope stamps
        are marked changed, then the search cache's access lists dropped. A failed mark raises."""
        async with self._drop_access_after({connector_id}):
            try:
                yield
            finally:
                await self.data_store_provider.graph_provider.kh_scope_mark_changed(connector_id)

    async def _right_limited_model(self, connector_id: str, app: dict[str, Any]) -> bool:
        """Whether ``app`` was limited to its creator with ``APP_LEVEL`` stored, which is put right here. No reader honours
        that model under the limit (``app_opens``); left stored, it would open every record once the limit is gone. To
        ``RECORD_LEVEL``: no type the licence gates is app-level company-wide, and lifting the limit writes the type's own.
        Raises when it is not written, a limit that changed since the read included."""
        if app.get("accessLimit") != AccessLimit.CREATOR.value or app.get("permissionModel") != PermissionModel.APP_LEVEL.value:
            return False
        ensure_written(
            await self.set_model_under_limit(connector_id, AccessLimit.CREATOR.value, PermissionModel.RECORD_LEVEL),
            f"the permission model of limited connector {connector_id}",
        )
        return True

    async def limit_unlicensed(self, connector_id: str, app: dict[str, Any]) -> None:
        """Limit an unlicensed connector (its app document ``app``) to its creator, or keep the limit it has. Once
        the limit is stored (for ``ORG``, with its ``permissionModel: APP_LEVEL``), the generation bump committed with it,
        so only the refreshes after the write run again: a crash may have left those undone, and writing again would
        bump the generation, and re-stamp the whole connector, on every call. A model the limit does not allow is put
        right (``_right_limited_model``). Raises like ``set_access_limit``.

        The licence watcher is told every time, once the write has returned or raised: one that raised may still
        have committed, and told before the commit it could read the connector as not limited and settle. Telling it
        about a connector that is not limited only makes it look again."""
        try:
            limit = app.get("accessLimit")
            if await self._right_limited_model(connector_id, app):
                return
            if limit and (limit != AccessLimit.ORG.value or app.get("permissionModel") == PermissionModel.APP_LEVEL.value):
                async with self._access_limit_refreshed(connector_id):
                    return
            await self.set_access_limit(connector_id, AccessLimit(limit) if limit else AccessLimit.CREATOR)
        finally:
            note_limited(connector_id)

    # ==================== The licence gate (permission_sync_gate) ====================

    async def apply_licence_gate(self, connector_id: str, *, full_sync: bool, can_lift: bool = True) -> bool:
        """At the start of a sync of this connector, before it reads the source.

        Unlicensed (``permission_sync_gate.gated``): limit it to its creator, or keep the limit it has
        (``limit_unlicensed``); a stored limit has its refreshes run again, so one that failed after the write
        committed is made good by the next attempt. Licensed while still limited: it owes a full sync, and only that one may lift the
        limit (``lift_access_limit``); content that changed while it was limited has no fresh permissions until then.
        Either way a stored model the limit does not allow is put right first (``_right_limited_model``).
        ``can_lift`` False (a source that lists only part of what it holds): none is owed, since none would lift the
        limit.

        Returns whether this run is that full sync. Raises when the licence, the app or a write cannot be read or
        written, so the sync does not start. A processor not yet initialized has no licence to read and changes
        nothing, as in ``_unlicensed``."""
        self.__dict__.setdefault("_permissions_skipped", set()).discard(connector_id)
        known_limited = self.__dict__.setdefault("_known_limited", set())
        known_limited.discard(connector_id)
        if not self.__dict__.get("_reads_licence"):
            return False
        graph = self.data_store_provider.graph_provider
        app = await graph.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        if not _gated(app):
            return False
        limit = app.get("accessLimit")
        if not await permission_sync_licensed(self.config_service):
            await self.limit_unlicensed(connector_id, app)
            known_limited.add(connector_id)
            return False
        await self._right_limited_model(connector_id, app)
        if limit is None or not can_lift:
            return False
        known_limited.add(connector_id)
        if not full_sync:
            await self.owe_full_sync(connector_id)
        return full_sync

    async def mark_app_messages_skipped(self, connector_id: str, *, skipped: bool) -> None:
        """Say on the connector whether its syncs left out the records only apps posted. Cleared as null together with
        ``appMessagesSkippedFrom`` in one write, so no reader sees the mark without its bound. A failed write raises: a
        sync that skips them must not leave answers reading as exact."""
        update: dict[str, Any] = ({ConnectorStateKeys.APP_MESSAGES_SKIPPED: True} if skipped else
                                  {ConnectorStateKeys.APP_MESSAGES_SKIPPED: None, ConnectorStateKeys.APP_MESSAGES_SKIPPED_FROM: None})
        ensure_written(
            await self.data_store_provider.graph_provider.update_node(connector_id, CollectionNames.APPS.value, update),
            f"whether connector {connector_id} skipped app messages",
        )

    async def app_messages_skipped_from(self, connector_id: str) -> int | None:
        """The stored ``appMessagesSkippedFrom``; a failed read raises, never reads as absent."""
        app = await self.data_store_provider.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, raise_on_error=True,
        )
        value = (app or {}).get(ConnectorStateKeys.APP_MESSAGES_SKIPPED_FROM)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    async def lower_app_messages_skipped_from(self, connector_id: str, from_ms: int) -> None:
        """Store a lower ``appMessagesSkippedFrom``; the caller passes only a value below the stored one. A failed
        write raises: records after a skip must not be committed while the bound says less was left out."""
        ensure_written(
            await self.data_store_provider.graph_provider.update_node(
                connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.APP_MESSAGES_SKIPPED_FROM: int(from_ms)}
            ),
            f"where connector {connector_id} began skipping app messages",
        )

    async def owe_full_sync(self, connector_id: str) -> None:
        """Make the connector's next sync a full one, also when a full one is running now. A failed write raises."""
        ensure_written(
            await self.data_store_provider.graph_provider.update_node(
                connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.PENDING_FULL_SYNC: True}
            ),
            f"the full sync owed by connector {connector_id}",
        )

    async def lift_access_limit(self, connector_id: str, permission_model: PermissionModel) -> bool:
        """After the full sync ``apply_licence_gate`` allowed ran to the end: clear the limit and put
        ``permission_model`` back, unless this run skipped a permission write, the install is unlicensed now or
        the limit is ``NONE`` (also one written meanwhile), which only its writer lifts. Returns whether it was lifted; raises like
        ``clear_access_limit``."""
        if connector_id in self.__dict__.get("_permissions_skipped", ()):
            return False
        if not await permission_sync_licensed(self.config_service):
            return False
        if not await self.clear_access_limit(connector_id, permission_model):
            return False
        self.__dict__.setdefault("_known_limited", set()).discard(connector_id)
        return True

    async def _unlicensed(
        self, connector_id: str | None, read: dict[str, Any] | None = None, *, tx_store: TransactionStore | None = None,
    ) -> bool:
        """True when this connector may not copy access from its source: the connector is company-wide and not a
        storage or database connector (``permission_sync_gate``), and the install has no licence for it. The licence is
        read only for such a connector. A failed read of the licence or the app raises. A processor not yet initialized
        has no licence to read and changes nothing. The app document, when read here, is put in ``read["app"]``.
        Also True to the end of a run that skipped a write of this connector (``held_permission_skips``).
        A caller with an open transaction gives its ``tx_store``: the app is read on that connection, not on a second one."""
        if not connector_id or not self.__dict__.get("_reads_licence"):
            return False
        if connector_id in (held_permission_skips() or ()):
            return True
        apps = self.__dict__.setdefault("_gated_apps", {})
        if connector_id not in apps:
            # Scope and type never change, so one read per connector.
            if tx_store is not None:
                found = await tx_store.get_nodes_by_field_in(
                    CollectionNames.APPS.value, "_key", [connector_id], raise_on_error=True,
                )
                app = found[0] if found else None
            else:
                app = await self.data_store_provider.graph_provider.get_document(
                    connector_id, CollectionNames.APPS.value, raise_on_error=True,
                )
            if read is not None:
                read["app"] = app
            apps[connector_id] = _gated(app)
        # An exempt connector never reads the licence, so it keeps writing while the licence cannot be read.
        return apps[connector_id] and not await permission_sync_licensed(self.config_service)

    async def stored_permission_warnings(self, connector_id: str) -> list[dict[str, object]]:
        """What the connector's last sync told its admin about access (``last_permission_warnings``), for a sync that did
        not read everything it judges them by. Raises when they cannot be read: "none" would take them off."""
        app = await self.data_store_provider.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, raise_on_error=True,
        )
        return stored_warnings((app or {}).get(ConnectorStateKeys.PERMISSION_WARNINGS))

    async def skips_permission_writes(self, connector_id: str | None) -> bool:
        """Whether a write of this connector's access is skipped: while it is unlicensed (``_unlicensed``), every
        grant, source group and role, membership, user-app link, and withdrawal of one, leaves what is stored as it
        is. That is "not read this time", not "the source has none". Content still syncs, and the limit set at sync
        start (``apply_licence_gate``) decides who reads it. A skip is noted for the sync in progress, which then
        does not lift the limit and keeps the groups and roles it did not write (``keep_skipped_groups``).

        A connector not limited yet (the licence lapsed after its run began licensed) is limited here, at the first
        skip, before it returns: a crash or a kill after it still leaves the connector limited, and only a licensed
        full sync lifts it. The skip is noted first, so a limit that cannot be set is still owed and the end of the
        run sets it (``limit_after_skipped_writes``); the failure raises, so the write and the run fail rather than go
        on writing content under access that is no longer kept up to date. Inside a store transaction the limit is
        not written (that would hold a second connection): ``AccessLimitOwed`` is raised instead, and the writers
        that open one call ``limit_if_licence_lapsed`` before it.

        Inside a sync run or a reindex batch (``held_permission_skips``), once it has skipped it skips to its end,
        even if the licence comes back: a connector that skipped a source read earlier in it would otherwise have that
        empty answer written as the source's access. Any other write, such as a webhook's, reads the licence every
        time."""
        read: dict[str, Any] = {}
        held = held_permission_skips()
        if held is None or connector_id not in held:
            if not await self._unlicensed(connector_id, read):
                return False
            if held is not None:
                held.add(connector_id)
        if get_run_sync_id() is not None:
            # Noted for the sync run only: a reindex or webhook skip beside a licensed run must not stop that run
            # from lifting the limit or from replacing memberships (``lift_access_limit``, ``keep_skipped_groups``).
            self.__dict__.setdefault("_permissions_skipped", set()).add(connector_id)
        known_limited = self.__dict__.setdefault("_known_limited", set())
        if connector_id not in known_limited:
            if in_store_transaction():
                raise AccessLimitOwed(f"connector {connector_id} must be limited before this transaction")
            app = read.get("app") or await self.data_store_provider.graph_provider.get_document(
                connector_id, CollectionNames.APPS.value, raise_on_error=True,
            )
            if app.get("accessLimit") is None:
                await self.limit_unlicensed(connector_id, app)
            known_limited.add(connector_id)
        return True

    async def limit_if_licence_lapsed(self, connector_ids: Iterable[str | None]) -> None:
        """Before a store transaction whose writes may be skipped: limit, in a transaction of its own and committed
        first, each of these connectors whose licence lapsed during its run (``skips_permission_writes``). A kill
        after it leaves the connector limited, and no transaction waits on a second connection for the limit."""
        for connector_id in {c for c in connector_ids if c}:
            await self.skips_permission_writes(connector_id)

    async def limit_after_skipped_writes(self, connector_id: str) -> None:
        """At the end of a run that skipped a permission write of this connector while it was not limited: the
        licence lapsed after the run began licensed, so ``apply_licence_gate`` did not limit it, and whatever the
        source took away from then on was not written. The limit is set now, as at the next start, so no one keeps
        reading what the source no longer lets them read. Raises like ``set_access_limit``.

        The backstop for the limit set at the first skip (``skips_permission_writes``): it acts only when that one
        failed, and a connector known to be limited is not read again."""
        if connector_id not in self.__dict__.get("_permissions_skipped", ()) \
                or connector_id in self.__dict__.get("_known_limited", ()):
            return
        app = await self.data_store_provider.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, raise_on_error=True,
        )
        if _gated(app) and app.get("accessLimit") is None:
            await self.limit_unlicensed(connector_id, app)
        elif _gated(app):
            # The first skip's write may have committed and then raised: the watcher has to learn of it anyway.
            note_limited(connector_id)
        self.__dict__.setdefault("_known_limited", set()).add(connector_id)

    async def keep_skipped_groups(self, connector_id: str) -> None:
        """Before the unlink after a full sync that skipped permission writes: every stored user group and role of the
        connector counts as seen, so their members and grants stay as they were. A failed read raises."""
        if connector_id not in self.__dict__.get("_permissions_skipped", ()):
            return
        async with self.data_store_provider.transaction() as tx_store:
            for collection in (CollectionNames.GROUPS.value, CollectionNames.ROLES.value):
                for doc in await tx_store.get_nodes_by_filters(
                    collection, {"connectorId": connector_id}, raise_on_error=True
                ) or []:
                    self._note_full_sync_seen(connector_id, collection, doc.get("_key") or doc.get("id"))
    @contextlib.asynccontextmanager
    async def _people_changed_after(self, people: list[str]) -> AsyncIterator[None]:
        """Move the permission epoch of each person in ``people`` (their user ids, filled in inside this) once the
        transaction inside this has ended, even when it raised: what they may open changed with a membership."""
        try:
            yield
        finally:
            if people:
                await notify_principals_changed(self.org_id or None, user_ids=people)

    @staticmethod
    async def _member_user_ids(tx_store: TransactionStore, user_keys: Iterable[str]) -> list[str]:
        """The user ids of these graph users: what a person's permission epoch is kept under.

        Raising: people who could not be read are not nobody. Taken for nobody, their epochs would not move, and each
        would go on reading what the change took away until the verdicts stored before it lapse."""
        keys = sorted({k for k in user_keys if k})
        if not keys:
            return []
        rows = await tx_store.get_nodes_by_field_in(
            CollectionNames.USERS.value, "id", keys, return_fields=["id", "userId"], raise_on_error=True,
        )
        return sorted({str(r["userId"]) for r in rows or [] if isinstance(r, dict) and r.get("userId")})

    @staticmethod
    async def _group_member_keys(tx_store: TransactionStore, group_id: str) -> set[str]:
        """The graph keys of a group's members: the users with an edge into it. Raising, as ``_member_user_ids``."""
        users = CollectionNames.USERS.value
        keys: set[str] = set()
        edges = await tx_store.get_edges_to_node(
            f"{CollectionNames.GROUPS.value}/{group_id}", CollectionNames.PERMISSION.value, raise_on_error=True,
        ) or []
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            if edge.get("_from"):
                collection, _, key = edge["_from"].partition("/")
            else:
                collection, key = edge.get("from_collection", ""), edge.get("from_id", "")
            if collection == users and key:
                keys.add(key)
        return keys

    async def _publish_membership_sync(
        self, membership_refreshes: Iterable[tuple[str, str | None]]
    ) -> None:
        """Ask indexing to recompute a VRID's membership arrays from the graph.

        **Call this only after the transaction has committed.** The consumer
        re-reads the graph, so an event published mid-transaction recomputes the
        *old* membership and writes it back — worse than not publishing, because
        it looks like a successful refresh.

        Takes ``(virtual_record_id, connector_id)`` pairs. The connector id is
        what fair scheduling lanes on: without it every refresh lands in the
        shared default lane, so one connector's re-sync would queue behind, and
        ahead of, every other connector's records.

        Keyed by VRID so a broker with key affinity keeps one record's refreshes
        in order.
        """
        unique: dict[str, str | None] = {}
        for vrid, connector_id in membership_refreshes:
            if vrid and vrid not in unique:
                unique[vrid] = connector_id
        if not unique:
            return
        # A record that changed group changed what it inherits access from.
        await self._access_changed(unique.values())
        await self.messaging_producer.send_messages(
            "record-events",
            [
                (
                    vrid,
                    {
                        "eventType": EventTypes.SYNC_VECTOR_MEMBERSHIP.value,
                        "timestamp": get_epoch_timestamp_in_ms(),
                        "payload": {
                            "virtualRecordId": vrid,
                            "orgId": self.org_id,
                            "connectorId": connector_id,
                        },
                    },
                )
                for vrid, connector_id in unique.items()
            ],
        )

    @staticmethod
    def _title_event_due(record: Record, existing_record: Record | None, *, restored: bool = False) -> bool:
        """Whether saving *record* over *existing_record* changed what its title point holds.

        Compared with the stored row, not with the indexing status: a record that is unchanged
        but not yet indexed needs no title event, its point is already there.
        """
        return (
            existing_record is None
            or restored
            or (bool(existing_record.is_placeholder) and not record.is_placeholder)
            or record.record_name != getattr(existing_record, "record_name", None)
            or record.record_group_id != getattr(existing_record, "record_group_id", None)
        )

    @staticmethod
    def _has_title_point(record: Record) -> bool:
        """Records that get no title point: internal ones, stubs, KB folders and unnamed records."""
        return (
            clean_record_title(record.record_name) is not None
            and not record.is_internal
            and not record.is_placeholder
            and record.mime_type not in FOLDER_MIME_TYPES
            and not (
                record.origin == OriginTypes.UPLOAD
                and isinstance(record, FileRecord)
                and record.is_file is False
            )
        )

    async def _publish_record_titles(
        self,
        upserts: Iterable[Record] = (),
        deletes: Iterable[tuple[str, str | None]] = (),
    ) -> None:
        """Publish the name of each record, so it is findable before it is indexed.

        **Call this only after the transaction has committed**: the consumer re-reads the graph.
        Never raises: the title is a hint, and a sync must not fail over it. A title that is not
        published stays missing until the record is next saved or the entity index is rebuilt. Names are kept out of the logs.
        """
        try:
            now = get_epoch_timestamp_in_ms()
            messages: dict[str, tuple[str, dict[str, Any]]] = {}
            for record in upserts:
                if not self._has_title_point(record):
                    continue
                messages[record.id] = (
                    record.id,
                    build_record_title_message(
                        org_id=self.org_id or record.org_id,
                        record_id=record.id,
                        record_name=clean_record_title(record.record_name),
                        connector_id=record.connector_id,
                        record_group_id=record.record_group_id,
                        event_type=TITLE_UPSERT,
                        timestamp=now,
                    ),
                )
            for record_id, connector_id in deletes:
                messages[record_id] = (
                    record_id,
                    build_record_title_message(
                        org_id=self.org_id,
                        record_id=record_id,
                        record_name=None,
                        connector_id=connector_id,
                        record_group_id=None,
                        event_type=TITLE_DELETE,
                        timestamp=now,
                    ),
                )
            if not messages:
                return
            acked = await self.messaging_producer.send_messages(
                Topic.RECORD_TITLE_EVENTS.value, list(messages.values())
            )
            refused = sum(1 for ok in acked if not ok)
            if refused:
                self.logger.warning(
                    "%d of %d record title event(s) were not accepted by the broker",
                    refused, len(messages),
                )
        except Exception as e:
            self.logger.warning("Record title events were not published (%s)", e)

    async def _create_hierarchy_edge(
        self,
        tx_store: TransactionStore,
        parent_id: str,
        parent_collection: str,
        child_id: str,
        child_collection: str,
    ) -> None:
        """Edge from parent to child, the one the knowledge hub traversal descends.

        BELONGS_TO runs from child to parent and so cannot be walked downwards;
        the hub's hierarchy is the PARENT_CHILD/ATTACHMENT subset of this edge.
        """
        ts = get_epoch_timestamp_in_ms()
        await tx_store.batch_create_edges(
            [{
                "from_id": parent_id,
                "from_collection": parent_collection,
                "to_id": child_id,
                "to_collection": child_collection,
                "relationshipType": RecordRelations.PARENT_CHILD.value,
                "createdAtTimestamp": ts,
                "updatedAtTimestamp": ts,
            }],
            collection=CollectionNames.NODE_RELATIONS.value,
        )

    @staticmethod
    async def _drop_shared_groups(tx_store: TransactionStore, record_id: str, group_ids: Iterable[str]) -> None:
        """Remove the membership, inheritance and hierarchy edges a record has to
        groups it is no longer shared into."""
        records, groups = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value
        for group_id in group_ids:
            await tx_store.delete_edge(record_id, records, group_id, groups, CollectionNames.BELONGS_TO.value)
            await tx_store.delete_edge(record_id, records, group_id, groups, CollectionNames.INHERIT_PERMISSIONS.value)
            await tx_store.delete_edge(group_id, groups, record_id, records, CollectionNames.NODE_RELATIONS.value)

    async def _reparent_orphans(
        self, tx_store: TransactionStore, orphans: list[dict], connector_id: str | None,
    ) -> None:
        """Re-point the children of a deleted record at what it hung under: the
        record in ``parent`` when the entry has one, their record group otherwise,
        else the app in ``app_id`` (a knowledge base, whose items have no group).

        The delete takes the hierarchy and inheritance edges that pointed at the
        record, so a survivor left alone would be visible only to its direct
        grantees; placed under the group when a record was above it, it would
        skip every restriction that record carries.

        Only a survivor that inherited from the deleted parent inherits from its
        new one: one with its own ACL would otherwise gain the new parent's
        readers. An entry without ``inherits`` inherits nothing, so an unknown
        fails closed. While the connector may not copy access (``_unlicensed``)
        only one whose deleted parent added nothing of its own inherits
        (``access_from_above``): whoever reads the new parent read it already.
        """
        licensed = not any(o.get("inherits") for o in orphans) or not await self._unlicensed(connector_id, tx_store=tx_store)
        under_a_record: list[dict] = []
        for orphan in orphans:
            record_id = orphan.get("record_id")
            record_group_id = orphan.get("record_group_id")
            parent: Record | None = orphan.get("parent")
            app_id = orphan.get("app_id")
            if not record_id or not (record_group_id or parent or app_id):
                continue
            if parent is None and not record_group_id:
                # A knowledge base item inherits from its app already; only its place in the tree is missing.
                await self._create_hierarchy_edge(
                    tx_store, app_id, CollectionNames.APPS.value, record_id, CollectionNames.RECORDS.value,
                )
                continue
            inherits = orphan.get("inherits", False) and (licensed or orphan.get("access_from_above", False))
            if parent is not None:
                await self._create_hierarchy_edge(
                    tx_store, parent.id, CollectionNames.RECORDS.value,
                    record_id, CollectionNames.RECORDS.value,
                )
                under_a_record.append({"id": record_id, "externalParentId": parent.external_record_id})
                if not self._parent_in_other_group(parent, record_group_id):
                    if inherits:
                        await tx_store.create_inherit_permissions_relation_record(record_id, parent.id)
                    continue
            await self._create_hierarchy_edge(
                tx_store, record_group_id, CollectionNames.RECORD_GROUPS.value,
                record_id, CollectionNames.RECORDS.value,
            )
            if inherits:
                await tx_store.create_inherit_permissions_relation_record_group(
                    record_id, record_group_id
                )
        if under_a_record:
            await tx_store.batch_update_nodes(under_a_record, CollectionNames.RECORDS.value)

    @staticmethod
    async def _record_above(
        tx_store: TransactionStore, connector_id: str | None, parent_external_id: str | None,
    ) -> Record | None:
        """The record a record hangs under, or None when it hangs off its group."""
        if not connector_id or not parent_external_id:
            return None
        return await tx_store.get_record_by_external_id(
            connector_id=connector_id, external_id=parent_external_id
        )

    async def _access_from_above(self, tx_store: TransactionStore, doc: dict, above: Record | None) -> bool:
        """Whether everyone who reads what a record hangs under (``above``, else its group) reads the record: it is live
        and OPEN, and inherits from it. Its children then gain no reader by inheriting from there instead."""
        if (
            not doc or not is_live_record(doc) or doc.get("isDeletedAtSource") or doc.get("isPlaceholder")
            or (doc.get("accessRule") or AccessRule.OPEN.value) != AccessRule.OPEN.value
        ):
            return False
        group_id = doc.get("recordGroupId")
        if above is not None and not self._parent_in_other_group(above, group_id):
            target = (above.id, CollectionNames.RECORDS.value)
        elif group_id:
            target = (group_id, CollectionNames.RECORD_GROUPS.value)
        else:
            return False
        return await tx_store.get_edge(
            doc.get("_key") or doc.get("id"), CollectionNames.RECORDS.value, *target, CollectionNames.INHERIT_PERMISSIONS.value,
            raise_on_error=True,
        ) is not None

    async def _cut_from_parent(
        self, tx_store: TransactionStore, record_id: str, record_group_id: str | None, parent_id: str,
        *, new_parent: Record | None = None, keep_listed: bool = False, app_id: str | None = None,
    ) -> dict | None:
        """Remove a record's inheritance edge to its parent record and, unless
        ``keep_listed``, the hierarchy edge from it.

        Returns the entry ``_reparent_orphans`` takes, or None when the record has
        neither ``new_parent``, a group nor ``app_id`` to fall back to. A failed read
        raises: taken for "did not inherit", it would leave the record without its readers.
        """
        inherits = await tx_store.get_edge(
            record_id, CollectionNames.RECORDS.value,
            parent_id, CollectionNames.RECORDS.value,
            CollectionNames.INHERIT_PERMISSIONS.value, raise_on_error=True,
        ) is not None
        if not keep_listed:
            await tx_store.delete_edge(
                parent_id, CollectionNames.RECORDS.value,
                record_id, CollectionNames.RECORDS.value,
                CollectionNames.NODE_RELATIONS.value,
            )
        await tx_store.delete_inherit_permissions_relation_record(record_id, parent_id)
        if not record_group_id and new_parent is None and not app_id:
            return None
        return {
            "record_id": record_id, "record_group_id": record_group_id,
            "inherits": inherits, "parent": new_parent, "app_id": app_id,
        }

    async def _collect_orphans(
        self, tx_store: TransactionStore, deleted_doc: dict | None, deleted_record_id: str,
    ) -> list[dict]:
        """Cut the children of a record about to be deleted from it and return them
        with what they fall back to: the record it hangs under, or their group
        when it hangs off its own.

        ``deleted_doc`` is the raw document ``get_record_by_key`` yields, not a Record.
        """
        if not deleted_doc:
            return []
        connector_id = deleted_doc.get("connectorId")
        external_id = deleted_doc.get("externalRecordId")
        if not connector_id or not external_id:
            return []

        children = list(await tx_store.get_records_by_parent(connector_id, external_id))
        if not children:
            return []
        new_parent = await self._record_above(tx_store, connector_id, deleted_doc.get("externalParentId"))
        # Read before the edges go; only an unlicensed connector asks (``_reparent_orphans``).
        from_above = await self._unlicensed(connector_id, tx_store=tx_store) and await self._access_from_above(
            tx_store, {**deleted_doc, "_key": deleted_record_id}, new_parent,
        )

        orphans: list[dict] = []
        for child in children:
            orphan = await self._cut_from_parent(
                tx_store, child.id, child.record_group_id, deleted_record_id, new_parent=new_parent
            )
            if orphan:
                orphan["access_from_above"] = from_above and child.record_group_id == deleted_doc.get("recordGroupId")
                orphans.append(orphan)

        if orphans:
            await tx_store.batch_update_nodes(
                [{"id": o["record_id"], "externalParentId": None} for o in orphans],
                CollectionNames.RECORDS.value,
            )
        return orphans

    async def _hand_children_back_to_their_groups(
        self, record: Record, record_group_id: str, stored_external_id: str, tx_store: TransactionStore,
        *, joined: bool,
    ) -> None:
        """Children a record leaves in another record group, by changing group or
        by syncing for real after standing in as a placeholder of theirs, stop
        inheriting from it and inherit from their own group. It still lists them.

        ``joined``: the record just moved into ``record_group_id``. A child synced into
        that group before it took its access from the group, past whatever restricts this
        record; it inherits from this record again."""
        orphans: list[dict] = []
        for child in await tx_store.get_records_by_parent(
            record.connector_id, stored_external_id, visibility=RecordVisibility.ALL
        ):
            if child.record_group_id == record_group_id:
                if joined and await tx_store.link_record_to_group(
                    child.id, record_group_id, inherit=False, browse_root=False
                ):
                    await tx_store.create_inherit_permissions_relation_record(child.id, record.id)
                continue
            if not child.record_group_id:
                continue
            orphan = await self._cut_from_parent(
                tx_store, child.id, child.record_group_id, record.id, keep_listed=True
            )
            if orphan:
                orphans.append(orphan)
        await self._reparent_orphans(tx_store, orphans, record.connector_id)

    async def _link_record_to_group(
        self, record: Record, record_group_id: str | None, tx_store: TransactionStore, existing_record: Record | None = None,
        narrowed_connectors: set[str] | None = None,
        *, parent_in_other_group: bool = False, parent_outside_group: bool = False, stored_under_its_id: bool = False,
    ) -> bool:
        """
        Create edges between record and record group.
        This should be called AFTER saving the record (when record.id is available).

        ``narrowed_connectors`` collects the record's connector when this write
        takes inherited access away (it leaves a group, or stops inheriting from
        the one it stays in), for the caller to drop after its commit.

        ``parent_in_other_group``: the answer of ``_handle_parent_record``. Such a
        record is placed in its own group the way one with no parent record is.

        ``stored_under_its_id``: the record was not found by its external id but
        is stored under its id (S3, GCS, Azure Blob and Files and network shares
        keep the id across a move), so it can hold the edges of where it was.

        Returns whether the record's group membership actually moved. The
        caller republishes the vector membership on that signal, and it is
        deliberately the *same* predicate that drives the edge rewrite below —
        anything else would let the graph and the chunks drift apart on a
        re-sync where nothing changed.
        """
        moved = False
        leaving_group_id = None

        group_changed = bool(
            existing_record and existing_record.record_group_id and existing_record.record_group_id != record_group_id
        )
        if group_changed:
            moved = True
            leaving_group_id = existing_record.record_group_id
        elif existing_record and not existing_record.record_group_id and record_group_id:
            # A stored record with no group that gains one changed membership too: its
            # chunks were written without this group, so drive-scoped search missed it.
            # A brand-new record is not stored yet, and the caller refreshes only one
            # whose stored VRID says it was indexed.
            moved = True

        joining_group_id = record_group_id if record.id else None
        # Unlicensed: no inherit edge to the group it joins is written or removed, and its share edges stay as
        # stored; only where it is filed changes. The edge to a group it leaves goes with the move, as when
        # licensed: it no longer sits there, and while the connector is limited its creator limit decides access.
        skip = await self.skips_permission_writes(record.connector_id)
        if joining_group_id or leaving_group_id:
            permissions_root = not record.parent_external_record_id or parent_in_other_group
            # Browse follows the parent record when it lives in this group, even if
            # permissions are taken from the group.
            browse_root = not record.parent_external_record_id or parent_outside_group

            # Only for a record with no parent record in this group: a nested one
            # inherits from the record above it, and _handle_parent_record owns
            # that edge. on_updated_record_permissions applies the same rule, or
            # the stored state would depend on which ran last.
            if skip:
                inherit = None  # left as stored
            elif record.inherit_permissions and permissions_root and not record.access_group_external_id:
                inherit = True
            elif existing_record is not None or stored_under_its_id:
                inherit = False
            else:
                # A record created moments ago cannot carry an inherit-permissions
                # edge yet, so deleting one is a guaranteed no-op round trip —
                # one per record, on the hot path of every full sync.
                inherit = None
            # Leaving the old group and joining the new one are one write: on Neo4j
            # each statement commits on its own, so a failure in between left the
            # record out of its old group but still inheriting that group's permissions.
            # A record with no parent record in this group hangs directly off it. A
            # nested one must not also get that edge, or the traversal would reach it
            # from the group while skipping every restriction in between; it may have
            # hung off the group before it gained a parent, so the edge is removed.
            removed_inherits = await tx_store.link_record_to_group(
                existing_record.id if leaving_group_id else record.id,
                joining_group_id,
                inherit=inherit,
                leaving_group_id=leaving_group_id,
                browse_root=browse_root if joining_group_id else None,
            )
            if narrowed_connectors is not None and (leaving_group_id or removed_inherits):
                narrowed_connectors.add(record.connector_id)

        if joining_group_id:
            if existing_record and not record.is_placeholder and (group_changed or existing_record.is_placeholder):
                await self._hand_children_back_to_their_groups(
                    record, record_group_id, existing_record.external_record_id, tx_store,
                    joined=group_changed and not skip,
                )

        prunes_shared = bool(record_group_id) and record.shared_groups_complete
        if not skip and (record.shared_with_me_record_group_ids or prunes_shared):
            # create_record_group_relation is an idempotent upsert and cannot
            # report insert-vs-noop, so the already-attached groups are read
            # once and diffed. Reporting every call as a move would republish
            # for every shared-with-me record on every sync — Drive team and Box
            # set this list on each one, so that is a permanent event storm, not
            # the rare over-report it might look like.
            attached_group_ids = {
                record_group_id_from_edge(edge)
                for edge in (
                    await tx_store.get_edges_from_node(
                        f"{CollectionNames.RECORDS.value}/{record.id}",
                        CollectionNames.BELONGS_TO.value,
                    )
                    or []
                )
            }
            listed_group_ids = {record_group_id}
            for external_group_id in record.shared_with_me_record_group_ids:
                shared_with_me_record_group = await tx_store.get_record_group_by_external_id(
                    connector_id=record.connector_id,
                    external_id=external_group_id
                )
                if shared_with_me_record_group:
                    listed_group_ids.add(shared_with_me_record_group.id)
                    await tx_store.create_record_group_relation(
                        record.id, shared_with_me_record_group.id
                    )
                    self._note_full_sync_seen(
                        record.connector_id, CollectionNames.RECORD_GROUPS.value, shared_with_me_record_group.id
                    )
                    if (
                        record.inherit_permissions
                        and record.connector_name in self.COMPLETE_SHARED_GROUP_CONNECTORS
                    ):
                        await tx_store.create_inherit_permissions_relation_record_group(
                            record.id, shared_with_me_record_group.id
                        )
                    # "Shared with Me" is a real second hierarchy parent, so the
                    # record is reachable both here and from its drive location.
                    await self._create_hierarchy_edge(
                        tx_store, shared_with_me_record_group.id, CollectionNames.RECORD_GROUPS.value,
                        record.id, CollectionNames.RECORDS.value,
                    )
                    if shared_with_me_record_group.id not in attached_group_ids:
                        moved = True
                else:
                    self.logger.warning(f"A shared with me record group of record {record.id} is not found in database")
            if prunes_shared:
                left_group_ids = attached_group_ids - listed_group_ids - {None}
                if left_group_ids:
                    await self._drop_shared_groups(tx_store, record.id, left_group_ids)
                    moved = True
                    if narrowed_connectors is not None:
                        narrowed_connectors.add(record.connector_id)

        return moved

    async def _handle_record_people(
        self, record: Record, tx_store: TransactionStore, *, may_have_edges: bool = True,
    ) -> None:
        """Link the record to the members it names (assignee, sender,
        reviewer...) and to the CRM account it belongs to; see
        ``record_people`` and ``record_organizations``."""

        def propagate(error: Exception) -> bool:
            return self._must_propagate(error, tx_store)

        await link_record_people(record, tx_store, self.logger, propagate, may_have_edges=may_have_edges)
        await link_record_organization(record, tx_store, self.logger, propagate)

    async def _handle_message_entity_edges(self, message: MessageRecord, tx_store: TransactionStore) -> None:
        """
        Create MENTIONED_IN and INVOLVED_IN entity relation edges for message records.

        - MENTIONED_IN: User → Record (for mentioned users) and RecordGroup → Record (for mentioned channels/groups)
        - INVOLVED_IN: User → Record (for authors who participated in the message/burst)

        Uses source IDs stored on the MessageRecord to resolve internal user/record-group IDs.
        """
        try:
            await tx_store.delete_edges_to(
                to_id=message.id,
                to_collection=CollectionNames.RECORDS.value,
                collection=CollectionNames.ENTITY_RELATIONS.value,
            )
        except Exception as e:
            if self._must_propagate(e, tx_store):
                raise
            self.logger.warning(f"Failed to delete existing entity relation edges for message {message.id}: {str(e)}")

        now = get_epoch_timestamp_in_ms()
        edges_to_create: list[dict[str, Any]] = []

        base_edge = {
            "_to": f"{CollectionNames.RECORDS.value}/{message.id}",
            "createdAtTimestamp": now,
            "updatedAtTimestamp": now,
        }
        if message.source_created_at is not None:
            base_edge["sourceTimestamp"] = message.source_created_at

        # MENTIONED_IN edges for mentioned users
        for source_uid in (message.mentioned_user_ids or []):
            if not source_uid:
                continue
            try:
                user = await tx_store.get_user_by_source_id(
                    source_user_id=source_uid, connector_id=message.connector_id,
                )
                if user and user.id:
                    edges_to_create.append({
                        **base_edge,
                        "_from": f"{CollectionNames.USERS.value}/{user.id}",
                        "edgeType": EntityRelations.MENTIONED_IN.value,
                    })
            except Exception as e:
                if self._must_propagate(e, tx_store):
                    raise
                self.logger.warning(f"Failed to resolve mentioned user {source_uid}: {e}")

        # MENTIONED_IN edges for mentioned channels/groups
        for source_gid in (message.mentioned_group_ids or []):
            if not source_gid:
                continue
            try:
                rg = await tx_store.get_record_group_by_external_id(
                    external_id=source_gid, connector_id=message.connector_id,
                )
                if rg and rg.id:
                    edges_to_create.append({
                        **base_edge,
                        "_from": f"{CollectionNames.RECORD_GROUPS.value}/{rg.id}",
                        "edgeType": EntityRelations.MENTIONED_IN.value,
                    })
            except Exception as e:
                if self._must_propagate(e, tx_store):
                    raise
                self.logger.warning(f"Failed to resolve mentioned group {source_gid}: {e}")

        # INVOLVED_IN edges for participating authors
        involved_ids = message.involved_user_source_ids or []
        if not involved_ids and message.author_id:
            involved_ids = [message.author_id]

        seen_involved: set = set()
        for source_uid in involved_ids:
            if not source_uid or source_uid in seen_involved:
                continue
            seen_involved.add(source_uid)
            try:
                user = await tx_store.get_user_by_source_id(
                    source_user_id=source_uid, connector_id=message.connector_id,
                )
                if user and user.id:
                    edges_to_create.append({
                        **base_edge,
                        "_from": f"{CollectionNames.USERS.value}/{user.id}",
                        "edgeType": EntityRelations.INVOLVED_IN.value,
                    })
            except Exception as e:
                if self._must_propagate(e, tx_store):
                    raise
                self.logger.warning(f"Failed to resolve involved user {source_uid}: {e}")

        if edges_to_create:
            await tx_store.batch_create_entity_relations(edges_to_create)
            self.logger.debug(
                f"Created {len(edges_to_create)} entity relation edges for message {message.id}"
            )

    @staticmethod
    def _stamp_queued_at(record: Record, stored: Record | None = None, *, start: bool = False) -> None:
        """Mark a record put in line for indexing, before its event is published.

        The stranded-record sweep ages rows on this, not on updated_at, which
        connectors may fill with source-system time: a Jira issue last edited a
        year ago otherwise looks stranded the moment it is synced. Stamped before
        the publish, so a failed one still leaves an ageable marker; never on a
        write that publishes nothing, which would keep postponing the recovery of
        a record whose event was lost.

        The record's run fields are stamped from the stored record it replaces (``stored``; None for a new one):
        an open run is continued, otherwise a new one starts. ``start`` forces a start (a record brought back from
        the trash).
        """
        if record.indexing_status in (
            ProgressStatus.NOT_STARTED.value,
            ProgressStatus.QUEUED.value,
        ):
            now = get_epoch_timestamp_in_ms()
            record.queued_at = now
            stored_run = None if start or stored is None else getattr(stored, "_stored_run", None)
            patch = run_reference(stored_run, WriteKind.QUEUE, now)
            record.first_queued_at = patch.get(FIRST_QUEUED_AT)
            record.indexing_attempts = patch.get(INDEXING_ATTEMPTS)
            held = getattr(stored, "_stored_run", None)
            record.clear_rebuild_claim = bool(held and held.get(REBUILD_CLAIM))

    @classmethod
    def _content_changed(cls, new_record: Record, old_record: Record) -> bool:
        """Whether indexing would read *new_record* differently from *old_record*.

        A new revision, but also the same bytes read as another file type (a GCS
        object whose Content-Type changed keeps its MD5 revision; a rename to
        another extension keeps a Drive revision). The save and a move decide on
        it alike. A code file's path is not compared here: it is part of its
        external id, so a save (matched on that id) cannot change it, and the
        stored row a save reads is a base Record with no file_path, which would
        read as a new path on every sync. A move compares it (_code_path_changed).
        """
        return (
            new_record.external_revision_id != old_record.external_revision_id
            or cls._file_type_changed(new_record, old_record)
        )

    @staticmethod
    def _reads_stored_role(record: Record, existing_record: Record) -> bool:
        """Whether the generated-outcome rule needs the stored role (R3): the switch on, the file not generated by its role,
        and stored with a generated outcome. Only then does the transactional save read it (its stored row is a base Record)."""
        return (
            getattr(record, "_generated_ok", None) is True
            and getattr(record, "file_role", None) != FileRole.GENERATED.value
            and DataSourceEntitiesProcessor._generated_outcome(existing_record)
        )

    @staticmethod
    def _generated_outcome(existing_record: Record) -> bool:
        """Whether the stored outcome is the one the switch gives a generated file: indexed symbols-only, or refused because the
        code graph could not read it (a source file with the same bytes is indexed as text instead)."""
        return (existing_record.indexing_status, existing_record.reason) in (
            (ProgressStatus.COMPLETED.value, GENERATED_SYMBOLS_ONLY),
            (ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, GENERATED_NOT_PARSED),
        )

    @staticmethod
    def _generated_outcome_changed(record: Record, existing_record: Record, stored_role: str | None) -> bool:
        """Whether an unchanged code file's generated role now decides another outcome than the stored one.

        Keyed on the outcome, not the role: "symbols-only by role" (the switch on and role generated) against a record stored
        with a generated outcome (``_generated_outcome``). Only GitHub/GitLab set ``_generated_ok``; None says nothing. A header-detected
        file (role source, symbols-only by its header) has stored role source, so it is left alone and does not loop.
        """
        generated_ok = getattr(record, "_generated_ok", None)
        if generated_ok is None:
            return False
        stored_so = DataSourceEntitiesProcessor._generated_outcome(existing_record)
        if generated_ok and getattr(record, "file_role", None) == FileRole.GENERATED.value:
            # R1: mark added (or switch on for a forced-in generated path)
            return not stored_so and existing_record.indexing_status == ProgressStatus.COMPLETED.value
        if not stored_so:
            return False
        if not generated_ok:
            return True  # R2: switch off
        return stored_role == FileRole.GENERATED.value  # R3: mark removed

    @classmethod
    def _keeps_stored_indexing(
        cls, record: Record, existing_record: Record, *, reindex_restored: bool, content_changed: bool = False,
        stored_role: str | None = None,
    ) -> bool:
        """Whether a connector save leaves the stored indexing state as it is.

        It does when the content indexing saw is unchanged and the stored status
        is an outcome for that content or work already under way. The connector's
        own status (the model's QUEUED default, or AUTO_INDEX_OFF from a filter)
        then applies only to what is not yet indexed: AUTO_INDEX_OFF still stops a
        QUEUED record before indexing starts, but cannot take back an outcome.

        Resetting the status instead made every sync queue each unchanged file
        that was not COMPLETED again, and erase its outcome until indexing
        reached it (a file share's unsupported files counted as queued).

        A stub (also a real record a narrowed filter turns back into one) is
        never indexed, so it keeps the AUTO_INDEX_OFF the save gave it.
        """
        if record.is_placeholder or reindex_restored:
            return False
        if cls._content_changed(record, existing_record):
            return False
        if cls._generated_outcome_changed(record, existing_record, stored_role):
            return False
        stored = existing_record.indexing_status
        if stored == ProgressStatus.QUEUED.value:
            return record.indexing_status != ProgressStatus.AUTO_INDEX_OFF.value
        if stored == ProgressStatus.AUTO_INDEX_OFF.value and existing_record.reason == INDEXING_STOPPED:
            # stopped by hand: a sync of the same content does not start it again. The caller can know of a change the revision does not show.
            return not content_changed
        return stored in INDEXING_OUTCOME_STATUSES or stored in INDEXING_PENDING_STATUSES

    @staticmethod
    def _reindexes_on_restore(record: Record, existing_record: Record) -> bool:
        """Whether a record a sync brings back from the trash is indexed again.

        It is even when unchanged: an item trashed before the trash kept vectors has none. A
        manual-only item that was never indexed stays so. Decided before the
        restore's write from the status the upsert would otherwise store. A
        stub is never indexed, so it is not queued even when the trashed copy
        was an indexed real record.
        """
        if record.is_placeholder:
            return False
        status = record.indexing_status
        if (
            record.origin == OriginTypes.UPLOAD
            and record.external_revision_id == existing_record.external_revision_id
        ):
            status = existing_record.indexing_status
        return not (
            status == ProgressStatus.AUTO_INDEX_OFF.value
            and existing_record.indexing_status != ProgressStatus.COMPLETED.value
        )

    @staticmethod
    def _new_record_status(status: str) -> str:
        """The status a record not stored yet is written with.

        A brand-new record must be stored NOT_STARTED, not the model's QUEUED default. `_mark_queued_after_publish` is a CAS
        from NOT_STARTED that runs only for records whose event was acked -- that is the whole guard against "marked QUEUED
        for an event that never published". Persisting QUEUED made that CAS a no-op, so a failed publish left the record
        QUEUED with no event behind it and nothing to ever pick it up (observed: 10 connector records stuck QUEUED for
        hours after a Redis outage). Only the default is remapped; a status a connector set deliberately (AUTO_INDEX_OFF,
        COMPLETED for KB folders, ...) is kept.
        """
        return ProgressStatus.NOT_STARTED.value if status == ProgressStatus.QUEUED.value else status

    @classmethod
    def _trash_outcome(cls, record: Record, existing_record: Record, *, publishes_event: bool) -> bool | None:
        """What a save does with a stored record that is in the trash: None leaves it there, else whether the restore re-indexes it.

        A user's delete holds until the purge even though the source still has the item. An item the connector deleted and
        the source has again comes back, but only on a path that publishes an index event: an item trashed before the trash
        kept vectors has none.
        """
        if not publishes_event or existing_record.delete_source != DeleteSource.CONNECTOR:
            return None
        return cls._reindexes_on_restore(record, existing_record)

    @classmethod
    def _saved_indexing(
        cls, record: Record, existing_record: Record, *, reindex_restored: bool,
        publishes_event: bool = True, content_changed: bool = False, stored_role: str | None = None,
    ) -> "SavedIndexing":
        """The indexing state a save of *record* over its stored row leaves, from the two rows alone (no write).

        ``status`` is what the save stores before a restore's re-queue, ``final_status`` the one it ends with.
        """
        keeps = False
        status = record.indexing_status
        if record.origin != OriginTypes.UPLOAD:
            # A content save with another checksum is new content, also under an unchanged revision.
            new_checksum = bool(
                content_changed and record.md5_hash and existing_record.md5_hash
                and record.md5_hash != existing_record.md5_hash
            )
            keeps = (
                not new_checksum
                and cls._keeps_stored_indexing(
                    record, existing_record, reindex_restored=reindex_restored, content_changed=content_changed,
                    stored_role=stored_role,
                )
            ) or (
                # A write that publishes no event changes no state: a re-queue with no event behind it strands the record.
                not publishes_event and not content_changed and not reindex_restored
                and record.indexing_status in _SYNC_DEFAULT_STATUSES
                and record.external_revision_id == existing_record.external_revision_id
                and not (existing_record.indexing_status == ProgressStatus.COMPLETED.value and not record.is_placeholder)
            )
            if keeps:
                # a stub is never indexed: the AUTO_INDEX_OFF the save gave it wins over a stale stored status
                status = status if record.is_placeholder else existing_record.indexing_status
            elif (
                existing_record.indexing_status == ProgressStatus.COMPLETED.value
                and not record.is_placeholder
            ):
                # Real content change on an already-indexed record: re-queue it,
                # even when the connector stamped AUTO_INDEX_OFF for a manual-only
                # filter. Honouring that stamp here downgraded a COMPLETED record
                # to AUTO_INDEX_OFF on every source change, which both lost the
                # fact that it had been indexed and left its stale vectors in
                # place with no event to correct them. Manual-only still holds for
                # records the user never indexed: this branch is reached only when
                # the stored status is already COMPLETED.
                status = ProgressStatus.NOT_STARTED.value
        elif record.external_revision_id == existing_record.external_revision_id:
            # KB uploads with unchanged content must keep their indexing status
            # (folders are created COMPLETED and must not be re-queued on metadata updates).
            keeps = True
            status = existing_record.indexing_status
        elif cls._left_by_a_replaced_file(record, existing_record):
            keeps = True
            status = existing_record.indexing_status
        elif record._replacing_content_rev is not None:
            # Not the object's status: a save that is run again has the one its first attempt kept.
            status = ProgressStatus.NOT_STARTED.value
        if not keeps:
            # The model's QUEUED default asks for indexing. Stored as NOT_STARTED
            # it is published, and turns QUEUED only once the event is acknowledged
            # (see the same remap for a new record).
            status = cls._new_record_status(status)
        final = ProgressStatus.NOT_STARTED.value if reindex_restored else status
        return SavedIndexing(keeps=keeps, status=status, final_status=final)

    @staticmethod
    def _left_by_a_replaced_file(record: Record, existing_record: Record) -> tuple[str, ...]:
        """The stored fields the save of an upload whose file was just replaced leaves alone, none if it is to be indexed: its
        status while it is held back from indexing, and all a run wrote if the new bytes are the very ones it is indexed from,
        whose event is then settled without a parse. Held back, it still loses its checksum: that names the old bytes."""
        if record.origin != OriginTypes.UPLOAD or record._replacing_content_rev is None:
            return ()
        if existing_record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value:
            return _HELD_BACK_FIELDS
        if (
            existing_record.indexing_status == ProgressStatus.COMPLETED.value
            and record._replacing_content_rev
            and (existing_record._stored_run or {}).get("contentRev") == record._replacing_content_rev
        ):
            return _INDEXED_FIELDS
        return ()

    @staticmethod
    def _carry_insert_only_fields(record: Record, existing_record: Record) -> None:
        """A record written over a stored one keeps the stored ``createdAtTimestamp`` and ``incarnationId``.

        The graph store enforces the same rule on the stored row; this makes the record this code hands on (events, logs, the
        return value) agree with it. A stored placeholder that the incoming record replaces is the first full write: the date
        is the earlier positive one, and the store is told so (``_promotes_stub``) because an ArangoDB bulk update cannot read the
        stored row. The id is never changed by a write."""
        if record_created_at_insert_only():
            if existing_record.is_placeholder and not record.is_placeholder:
                record.created_at = positive_min(existing_record.created_at, record.created_at) or record.created_at
                record._promotes_stub = True
            elif existing_record.created_at:
                record.created_at = existing_record.created_at
        record.incarnation_id = getattr(existing_record, "incarnation_id", None)

    async def _handle_new_record(self, record: Record, tx_store: TransactionStore) -> None:
        self.logger.debug("Upserting new record: %s", record.record_name)
        prepare_record_links(record, None, reads_links=isinstance(record, _LINK_HOLDER_TYPES))
        # A record made again under its key starts with the access its source gives it now. A slice does this in one statement for
        # the records it reads as missing (``_BatchLookups.prefetch_records``); one deleted after that read is done here.
        if record._known_new and not (isinstance(tx_store, _BatchLookups) and record.id in tx_store.cleared_keys):
            await tx_store.delete_access_edges_of_missing_records([record.id])
        await tx_store.batch_upsert_records([record])

    async def _handle_updated_record(
        self,
        record: Record,
        existing_record: Record,
        tx_store: TransactionStore,
        old_path: str | None,
    ) -> list[PendingMove]:
        self.logger.debug("Updating existing record: %s, version %d -> %d",
        record.record_name, existing_record.version, record.version)

        prepare_record_links(record, existing_record, reads_links=isinstance(record, _LINK_HOLDER_TYPES))
        await tx_store.batch_upsert_records([record])

        pending_moves: list[PendingMove] = []

        name_changed = record.record_name != existing_record.record_name
        parent_changed = (
            getattr(record, "parent_external_record_id", None)
            != getattr(existing_record, "parent_external_record_id", None)
        )
        # record.record_group_id is already the NEW group id here --
        # _handle_record_group runs (and overwrites it) before this method is
        # called, both from _process_record's own call site and from
        # on_record_metadata_update's explicit second call. A record
        # reassigned to a different space/project/drive gets a new
        # records/<connector_id>/<group>/... prefix even when its name and
        # parent folder are unchanged, so this must trigger a move on its
        # own, same as name_changed/parent_changed.
        group_changed = (
            getattr(record, "record_group_id", None)
            != getattr(existing_record, "record_group_id", None)
        )
        if not (name_changed or parent_changed or group_changed):
            return pending_moves
        if old_path is None:
            return pending_moves

        storage_cleanup = self._get_storage_cleanup()
        if not storage_cleanup:
            return pending_moves

        if isinstance(lookups := tx_store, _BatchLookups):
            # The path walks the stored parent edges, so the new parent edge this record's sync holds back goes first.
            await lookups.flush()
        try:
            new_path = await storage_cleanup.build_record_path(record, transaction=tx_store.txn)
        except Exception as e:
            if self._must_propagate(e, tx_store):
                raise
            self.logger.warning(
                "Failed to compute new path for record %s: %s", record.id, str(e)
            )
            return pending_moves
        if new_path is None:
            return pending_moves

        owner = await self._blob_move_owner(
            record, existing_record, storage_cleanup, transaction=tx_store.txn, tx_store=tx_store,
        )
        pending_moves.append((self.org_id, old_path, new_path, owner))
        return pending_moves

    async def _group_move_owner(
        self,
        storage_cleanup: StorageCleanupHelper,
        record_group_id: str,
        transaction: str | None = None,
    ) -> list[tuple[str, ...]]:
        """The owners of a record group's PendingMoves: every vrid stored under it,
        in batches of at most ``_MAX_FOLDER_MOVE_VRIDS``, one move each.

        Two groups whose names sanitize alike ("Team" and "Team", "a/b" and
        "a_b") share one storage prefix; naming the moved group's content keeps
        the other group's files where they are, so the prefix is never moved
        whole. When the content cannot be listed the move is skipped: the copies
        stay readable where they are and follow the group when re-indexed.
        """
        try:
            vrids = list(
                await storage_cleanup.graph_provider.get_record_group_virtual_record_ids(
                    record_group_id, transaction=transaction,
                )
            )
        except Exception as e:
            self.logger.error(
                "Could not list content of record group %s; its stored content is not moved: %s",
                record_group_id, e,
            )
            return []
        return [
            tuple(vrids[i:i + _MAX_FOLDER_MOVE_VRIDS])
            for i in range(0, len(vrids), _MAX_FOLDER_MOVE_VRIDS)
        ] or [()]

    async def _blob_move_owner(
        self,
        record: Record,
        old_record: Record,
        storage_cleanup: StorageCleanupHelper,
        transaction: str | None = None,
        tx_store: TransactionStore | None = None,
    ) -> str | tuple[str, ...] | None:
        """The ``owner`` of a PendingMove for *record* (see PendingMove)."""
        vrid = (
            getattr(record, "virtual_record_id", None)
            or getattr(old_record, "virtual_record_id", None)
        )
        if not vrid and not (isinstance(record, FileRecord) and record.is_file is False):
            return None
        # A sanitized name can equal a sibling's ("a/b" vs "a_b", "Q1: Plan" vs
        # "Q1_ Plan", two "Reports"), so both share one prefix. The single-vrid
        # guard only protects the record's own documents; naming everything it
        # stores beneath it keeps the move from sweeping up the twin's children.
        try:
            descendants = list(
                await storage_cleanup.graph_provider.get_descendant_virtual_record_ids(
                    record.id, transaction=transaction,
                )
            )
        except Exception as e:
            if self._must_propagate(e, tx_store):
                raise
            self.logger.warning(
                "Could not list content under record %s; moving its whole storage prefix: %s",
                record.id, str(e),
            )
            return vrid or None
        owned = ([vrid] if vrid else []) + [v for v in descendants if v != vrid]
        if len(owned) > _MAX_FOLDER_MOVE_VRIDS:
            # Keeps the move-tree request well under Node's 10 MB JSON limit;
            # a request that large would fail the move outright.
            self.logger.warning(
                "Record %s holds %d records; moving its whole storage prefix",
                record.id, len(owned),
            )
            return vrid or None
        return tuple(owned)

    async def _handle_record_permissions(
        self,
        record: Record,
        permissions: list[Permission],
        tx_store: TransactionStore,
        *,
        replace: bool = False,
    ) -> None:
        if await self.skips_permission_writes(record.connector_id):
            return
        # A failure is raised, not logged: caught here, the surrounding write went on
        # to commit the record with no permissions and nothing ever retried it.
        record_permissions = await self._record_permission_edges(record, permissions, tx_store)
        await self._write_permission_edges(
            tx_store, record.id, CollectionNames.RECORDS.value, record_permissions, replace=replace
        )

    async def _record_permission_edges(
        self, record: Record, permissions: list[Permission], tx_store: TransactionStore
    ) -> list[dict]:
        """The PERMISSION edges into the record for every permission whose principal is in the graph."""
        record_permissions = []

        for permission in permissions:
            # Permission edges: Entity (User/Group) → Record
            to_id = record.id
            to_collection = CollectionNames.RECORDS.value
            from_id = None
            from_collection = None

            if permission.entity_type == EntityType.USER.value:
                account = await self._account_principal(tx_store, record.connector_id, permission.external_id)
                if account:
                    from_id, from_collection = account
                elif permission.email:
                    resolved = await self._resolve_principal(
                        permission.email, tx_store, account=(record.connector_id, permission.external_id)
                    )
                    if resolved:
                        from_id, from_collection = resolved
                elif permission.external_id:
                    # A source that hides emails grants by its own user id. A failed read is raised, as for
                    # groups and roles: taken for "no such user", a replace would remove that user's grant.
                    user = await tx_store.get_user_by_source_id(
                        permission.external_id, record.connector_id, raise_on_error=True,
                    )
                    if user is None:
                        self.logger.warning(
                            "A user named by source id for connector %s is not found; record %s gets no grant from it",
                            record.connector_id, record.id,
                        )
                        continue
                    from_id, from_collection = user.id, CollectionNames.USERS.value

            elif permission.entity_type == EntityType.GROUP.value:
                user_group = None
                if permission.external_id:
                    # Look up group by external_id
                    user_group = await tx_store.get_user_group_by_external_id(
                        connector_id=record.connector_id,
                        external_id=permission.external_id,
                        raise_on_error=True,
                    )

                if user_group:
                    from_id = user_group.id
                    from_collection = CollectionNames.GROUPS.value
                else:
                    self.logger.warning(f"A user group granted record {record.id} is not found in database")
                    continue
            elif permission.entity_type == EntityType.ROLE.value:
                user_role = None
                if permission.external_id:
                    user_role = await tx_store.get_app_role_by_external_id(
                        external_id=permission.external_id, connector_id=record.connector_id, raise_on_error=True
                    )
                if user_role:
                    from_id = user_role.id
                    from_collection = CollectionNames.ROLES.value
                else:
                    self.logger.warning(f"User role with external ID {permission.external_id} for {record.connector_name} and connector_id {record.connector_id} not found in database")
                    continue
            elif permission.entity_type == EntityType.ORG.value:
                from_id = self.org_id
                from_collection = CollectionNames.ORGS.value

            # elif permission.entity_type == EntityType.DOMAIN.value:
            #     domain = await tx_store.get_domain_by_external_id(permission.external_id)
            #     if domain:
            #         from_id = domain.id
            #         from_collection = CollectionNames.DOMAINS.value

            # elif permission.entity_type == EntityType.ANYONE.value:
            #     from_id = None  # Anyone doesn't have an ID
            #     from_collection = CollectionNames.ANYONE.value

            # elif permission.entity_type == EntityType.ANYONE_WITH_LINK.value:
            #     from_id = None  # Anyone with link doesn't have an ID
            #     from_collection = CollectionNames.ANYONE_WITH_LINK.value

            if from_id and from_collection:
                record_permissions.append(permission.to_arango_permission(from_id, from_collection, to_id, to_collection))
                is_external = _EXTERNAL_MEMBER.get()
                if (is_external and permission.entity_type == EntityType.USER.value and permission.email
                        and is_external(permission.email)):
                    await tx_store.ensure_app_membership(from_id, from_collection, record.connector_id, is_external=True)

        return record_permissions

    @staticmethod
    async def _write_permission_edges(
        tx_store: TransactionStore, to_id: str, to_collection: str, edges: list[dict], *, replace: bool
    ) -> None:
        # Old edges go in the same call as the new ones, after every principal is
        # resolved: on Neo4j a delete issued first committed on its own, so a group
        # whose rewrite failed lost all its members until the next sync.
        if replace:
            await tx_store.replace_edges_to(to_id, to_collection, edges, CollectionNames.PERMISSION.value)
        elif edges:
            await tx_store.batch_create_edges(edges, collection=CollectionNames.PERMISSION.value)

    async def _resolve_principal(
        self, email: str, tx_store: TransactionStore, create_if_missing: bool = True,
        *, account: tuple[str | None, str | None] | None = None,
    ) -> tuple[str, str] | None:
        """
        Resolve an email to the graph principal a permission edge can originate from,
        returning ``(id, collection)``.

        A platform user wins over a Person; an email belonging to neither is an external
        collaborator and, when ``create_if_missing`` is true, gets a Person created for
        it, so that grants made to people outside the workspace are represented rather
        than dropped.

        ``create_if_missing=False`` is for callers that must not create anything —
        e.g. ``on_external_app_users``, whose contract is to grant a membership edge to
        a principal some other write already established, not to originate one. Passing
        false there turns an unresolved email into a no-op instead of a Person with no
        permission edge behind it.

        The returned id is whatever survived the upsert, never the optimistic uuid4 on
        the local Person — a concurrent sync may have created the node first.

        Deliberately not memoized. A Person becomes a User the moment its owner signs up
        or joins the workspace, so any cache keyed on email is wrong from that instant
        until it is cleared, and permission edges written in between land on the stale
        Person while the real User node gets none. The lookup this replaces was already
        one query per user permission per record, so resolving every time costs no more
        than before for members, and at most two extra queries for an external
        collaborator — which is the only case that reaches past the first branch.

        ``account`` is ``(connector_id, source id the grant names)`` for a grant from a connector: a user whose
        address that connector saw pass to another account is resolved only when the grant names the current one
        (``_holds_address``); otherwise None, and no Person stands in.

        None means the email has no principal. A lookup that fails raises instead:
        every caller writes the principals it is given, several by replacing what was
        there, so "could not be read" answered as None took a grant or a membership
        away without an error or a retry.
        """
        user = await tx_store.get_user_by_email(email, raise_on_error=True, org_id=self.org_id)
        if user:
            if account and not await self._holds_address(account[0], email, account[1], user.id):
                return None
            return (user.id, CollectionNames.USERS.value)

        person = await tx_store.get_person_by_email(email, self.org_id, raise_on_error=True)
        if person and not create_if_missing:
            return (person.id, CollectionNames.PEOPLE.value)
        if person:
            # A grant writer takes the person's lock (the upsert's, held to its commit): the external-collaborator reaper deletes a person left with
            # no edge only under that lock, so it sees this grant, or this upsert finds the person gone and creates it again.
            kept = await tx_store.upsert_person_by_email(
                Person(email=person.email or email.lower(), org_id=self.org_id), raise_on_error=True
            )
            return ((kept or person.id), CollectionNames.PEOPLE.value)

        if not create_if_missing:
            return None

        person_id = await tx_store.upsert_person_by_email(
            Person(email=email.lower(), org_id=self.org_id), raise_on_error=True
        )
        if person_id:
            self.logger.debug("Created person %s for an external address", person_id)
            return (person_id, CollectionNames.PEOPLE.value)

        return None

    @retry_on_deadlock()
    async def add_record_permissions(self, record: Record, permissions: list[Permission]) -> None:
        """Add direct grants to a stored record and keep every grant it has. Its group, inherit edge and access rule
        are left as they are: for a caller that knows some grants are missing but cannot name every stored one, so a
        rewrite (``on_updated_record_permissions``) would drop those. Principals resolve as in every grant write.
        Raises on failure, so the caller can try again. The access cache is dropped even when the write fails after
        a grant (see ``_drop_access_after``): the next run finds that grant stored and adds nothing."""
        if not record.connector_id:
            # Without it the ownership check cannot compare connectors and no access cache would be told.
            raise ValueError("record has no connector_id")
        if not permissions or await self.skips_permission_writes(record.connector_id):
            return
        widened_connectors: set[str] = set()
        try:
            async with self._drop_access_after(widened_connectors, record.org_id), self._sync_transaction() as tx_store:
                if _owned_elsewhere(
                    await tx_store.get_record_by_key(record.id, raise_on_error=True), self.org_id, record.connector_id
                ):
                    self.logger.error(
                        "Not adding permissions to record %s: it is a record of another connector or org", record.id,
                    )
                    return
                widened_connectors.add(record.connector_id)
                await self._handle_record_permissions(record, permissions, tx_store, replace=False)
        except Exception as e:
            # The class only: a driver's error text can quote the stored values.
            self._log_failure(f"Failed to add permissions to record {record.id}: {type(e).__name__}", e)
            raise

    @retry_on_deadlock()
    async def remove_record_permissions(self, record: Record, principals: list[str]) -> None:
        """Delete the direct grants into a stored record from the given principals (``<collection>/<key>`` of a user,
        group, person or source account) and keep every other grant: for a caller that may remove some grants but cannot
        name every stored one. The access cache is dropped even when the write fails after a delete (see
        ``_drop_access_after``), and a deadlock runs it again. Raises on failure, so the caller can try again."""
        if not record.connector_id:
            # Without it the ownership check cannot compare connectors and no access cache would be told.
            raise ValueError("record has no connector_id")
        if not principals or await self.skips_permission_writes(record.connector_id):
            return
        named = {
            CollectionNames.USERS.value, CollectionNames.GROUPS.value, CollectionNames.PEOPLE.value,
            CollectionNames.SOURCE_ACCOUNTS.value,
        }
        edges = [
            {"from_id": key, "from_collection": collection, "to_id": record.id,
             "to_collection": CollectionNames.RECORDS.value}
            for collection, _, key in (principal.partition("/") for principal in principals)
            if collection in named and key
        ]
        if not edges:
            return
        narrowed_connectors: set[str] = set()
        try:
            async with self._drop_access_after(narrowed_connectors, record.org_id), self._sync_transaction() as tx_store:
                if _owned_elsewhere(
                    await tx_store.get_record_by_key(record.id, raise_on_error=True), self.org_id, record.connector_id
                ):
                    self.logger.error(
                        "Not removing permissions from record %s: it is a record of another connector or org", record.id,
                    )
                    return
                narrowed_connectors.add(record.connector_id)
                await tx_store.batch_delete_edges(edges, collection=CollectionNames.PERMISSION.value)
        except Exception as e:
            # The class only: a driver's error text can quote the stored values.
            self._log_failure(f"Failed to remove permissions from record {record.id}: {type(e).__name__}", e)
            raise

    @retry_on_deadlock()
    async def on_updated_record_permissions(
        self, record: Record, permissions: list[Permission], *, read_at_source: bool = True
    ) -> None:
        """``read_at_source``: False for an item the sync did not read, so its progress does not say it was found."""
        self.logger.debug(f"Starting permission update for record: {record.record_name} ({record.id})")
        pending_moves: list[PendingMove] = []

        moved_virtual_record_ids: list[tuple[str, str | None]] = []
        membership_moved = False
        unlisted_group_ids: set[str] = set()
        relink_people = False
        # Unlicensed: where the record is filed still changes; its grants, inherit edges and rule stay as stored.
        skip = await self.skips_permission_writes(record.connector_id)
        try:
            async with self._sync_transaction(explicit=True) as tx_store:
                # Every write below goes to record.id, whoever stored it. Locked before it is read.
                await tx_store.lock_stored_records([record], self.org_id or record.org_id)
                stored = await tx_store.get_record_by_key(record.id, raise_on_error=True)
                if _owned_elsewhere(stored, self.org_id, record.connector_id):
                    self.logger.error(
                        "Not updating permissions of %s (%s): it is a record of another connector or org",
                        record.record_name, record.id,
                    )
                    return
                # If BELONGS_TO was removed (e.g. full sync deletes sync edges), restore structural
                # edges only; permissions are still applied in this method below.
                record_node_id = f"{CollectionNames.RECORDS.value}/{record.id}"
                belongs_to_edges = await tx_store.get_edges_from_node(
                    record_node_id, CollectionNames.BELONGS_TO.value
                )
                if not belongs_to_edges:
                    self.logger.debug(
                        "No BELONGS_TO edge for record %s; running _process_record without permissions "
                        "to restore graph edges",
                        record.record_name,
                    )
                    # A permission write is not about content, and no event follows it.
                    await self._keep_stored_content(record, tx_store)
                    _, inner_moves = await self._process_record(
                        record, [], tx_store, moved_virtual_record_ids,
                        publishes_event=False,
                    )
                    pending_moves.extend(inner_moves)
                elif not skip and (record.shared_with_me_record_group_ids or record.shared_groups_complete):
                    # The record already has BELONGS_TO edges (e.g. to the owner's "My Drive"), but
                    # the shared-with-me edge for *this* user may still be missing because
                    # _process_record is skipped in the belongs_to_edges branch above.
                    # create_record_group_relation is an idempotent upsert, so it
                    # cannot report insert-vs-noop. The edges were fetched just
                    # above, so diffing against them tells a genuine new share
                    # from a re-sync for free — which is what keeps a tight
                    # permission-sync loop from storming the topic.
                    attached_group_ids = {
                        record_group_id_from_edge(edge) for edge in belongs_to_edges
                    }
                    listed_group_ids: set[str | None] = {None}
                    for external_group_id in record.shared_with_me_record_group_ids:
                        self.logger.debug(
                            "Creating shared-with-me record group relation for record %s and record group %s",
                            record.record_name,
                            external_group_id,
                        )
                        shared_with_me_rg = await tx_store.get_record_group_by_external_id(
                            connector_id=record.connector_id,
                            external_id=external_group_id,
                        )
                        if shared_with_me_rg:
                            listed_group_ids.add(shared_with_me_rg.id)
                            await tx_store.create_record_group_relation(record.id, shared_with_me_rg.id)
                            if (
                                record.inherit_permissions
                                and record.connector_name in self.COMPLETE_SHARED_GROUP_CONNECTORS
                            ):
                                await tx_store.create_inherit_permissions_relation_record_group(
                                    record.id, shared_with_me_rg.id
                                )
                            # The second hierarchy parent too, as
                            # _link_record_to_group writes it.
                            await self._create_hierarchy_edge(
                                tx_store, shared_with_me_rg.id, CollectionNames.RECORD_GROUPS.value,
                                record.id, CollectionNames.RECORDS.value,
                            )
                            if shared_with_me_rg.id not in attached_group_ids:
                                membership_moved = True
                        else:
                            self.logger.warning(
                                "A shared with me record group of record %s is not found in database",
                                record.id,
                            )
                    if record.shared_groups_complete:
                        unlisted_group_ids = attached_group_ids - listed_group_ids

                # Every principal and the group are looked up first, then the old edges,
                # the new ones and the inherit edge go in one write: on Neo4j each
                # statement commits on its own, so a failure partway left the new
                # permissions beside an inherit edge the record should have lost.
                edges = await self._record_permission_edges(record, permissions, tx_store) if permissions and not skip else []
                record_group = await tx_store.get_record_group_by_external_id(
                    connector_id=record.connector_id,
                    external_id=record.external_record_group_id,
                )
                # Without its own group known, any attached group could be that one.
                left_group_ids = unlisted_group_ids - {record_group.id} if record_group else set()
                if left_group_ids:
                    await self._drop_shared_groups(tx_store, record.id, left_group_ids)
                    membership_moved = True
                if membership_moved:
                    # The VRID has to come from the *stored* record. Callers here
                    # build a fresh Record from the source payload, and a connector
                    # never sets a VRID — it is minted during indexing — so reading
                    # it off `record` would silently never publish. Read only on a
                    # change: a genuinely new share is rare, permission sync is not.
                    stored_record = await tx_store.get_record_by_external_id(
                        connector_id=record.connector_id,
                        external_id=record.external_record_id,
                    )
                    if stored_record and stored_record.virtual_record_id:
                        moved_virtual_record_ids.append((stored_record.virtual_record_id, record.connector_id))
                parent_record = None
                if record.parent_external_record_id:
                    parent_record = await tx_store.get_record_by_external_id(
                        connector_id=record.connector_id,
                        external_id=record.parent_external_record_id,
                    )
                parent_outside_group = self._parent_in_other_group(
                    parent_record, record_group.id if record_group else None, record.external_record_group_id
                )
                parent_in_other_group = parent_outside_group or bool(record.inherit_permissions_from_group)
                # The group edge belongs to a record with no parent record. A nested
                # one inherits from the record above it, and a group edge would let
                # the traversal reach it from the group while skipping every
                # restriction in between.
                inherits_group = bool(record.inherit_permissions) and (
                    not record.parent_external_record_id or parent_in_other_group
                )
                if not skip:
                    self.logger.debug("Replacing permissions of record %s with %d edge(s)", record.id, len(edges))
                    await tx_store.replace_record_permissions(
                        record.id,
                        edges,
                        record_group.id if record_group else None,
                        inherit=inherits_group,
                    )
                # Permissions may come from the group while browse stays on the
                # parent record. A group hierarchy edge would list the record twice.
                if record_group and record.parent_external_record_id and not parent_outside_group:
                    await tx_store.delete_edge(
                        record_group.id, CollectionNames.RECORD_GROUPS.value,
                        record.id, CollectionNames.RECORDS.value,
                        CollectionNames.NODE_RELATIONS.value,
                    )
                # An item that stops inheriting must stop reaching its parent
                # record's grants.
                if parent_record is not None and not skip:
                    if record.inherit_permissions and not parent_in_other_group:
                        await tx_store.create_inherit_permissions_relation_record(
                            record.id, parent_record.id
                        )
                    else:
                        await tx_store.delete_inherit_permissions_relation_record(
                            record.id, parent_record.id
                        )
                # The access rule arrives with the permissions.
                if not record.is_placeholder and not skip:
                    await tx_store.batch_update_nodes(
                        [{"_key": record.id, "accessRule": record.access_rule.value}],
                        CollectionNames.RECORDS.value,
                    )
                self._note_full_sync_seen(record.connector_id, CollectionNames.RECORDS.value, record.id)
                self._note_full_sync_seen(record.connector_id, PERMISSIONS_REWRITTEN, record.id)
                self._note_record_access(record, listed=True)
                # The sync read the item and only its sharing was written: found, and unchanged.
                if (
                    read_at_source and isinstance(stored, dict)
                    and is_live_record(stored) and not stored.get("isPlaceholder")
                ):
                    self._note_sync_progress(record, record, restored_from_trash=False, content_changed=False)
                if record_group:
                    self._note_full_sync_seen(
                        record.connector_id, CollectionNames.RECORD_GROUPS.value, record_group.id
                    )

                self.logger.debug(f"Successfully updated permissions for record: {record.id}")
                relink_people = record.shared_with is not None and bool(belongs_to_edges)

            await self._access_changed([record.connector_id], record.org_id)
            await self._publish_membership_sync(moved_virtual_record_ids)
            await self._flush_pending_blob_moves(pending_moves)
            if relink_people:
                await self._relink_people_after_share_change(record)

        except Exception as e:
            self._log_failure(f"Failed to update permissions for record {record.id}: {e}", e, exc_info=True)
            raise

    def start_chat_author_backfill(self, connector_id: str) -> None:
        """Starts, beside the sync, the copy of the authors of the connector's older chat records (``chat_author_backfill``):
        detached, once per connector in this process, and nothing on a store that is not a graph."""
        start_chat_author_backfill(getattr(self.data_store_provider, "graph_provider", None), self.org_id, connector_id, self.logger)

    async def link_record_commenters(self, record: Record, commenters: list[Commenter], *, unlinked: int = 0) -> None:
        """Write ``record``'s commenters and ``commenterCount`` from comments read outside its sync (the indexing
        stream, a commenter backfill). Its other person edges stay as the sync wrote them. Nothing is written for a
        connector that is not a commenter writer. A failure is raised; the caller decides whether its work fails."""
        if not writes_commenters(record.connector_name):
            return
        only = commenters_only(record, commenters, unlinked=unlinked)
        # The edges and the count commit together even where transactions are off by default
        # (NEO4J_EXPLICIT_TRANSACTIONS=false): new edges beside an old equal count would read as complete.
        async with self._sync_transaction(explicit=True) as tx_store:
            await link_record_people(only, tx_store, self.logger, lambda e: self._must_propagate(e, tx_store))

    async def records_with_commenter_count(self, record_ids: list[str]) -> set[str]:
        """Those of ``record_ids`` whose node stores a ``commenterCount``: their commenters were written, so a
        commenter backfill owes them nothing. A failed read raises."""
        if not record_ids:
            return set()
        docs = await self.data_store_provider.graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORDS.value, "_key", record_ids, return_fields=["_key", COMMENTER_COUNT_FIELD],
            raise_on_error=True,
        )
        return {
            str(doc.get("_key") or doc.get("id")) for doc in docs
            if isinstance(doc.get(COMMENTER_COUNT_FIELD), int) and not isinstance(doc.get(COMMENTER_COUNT_FIELD), bool)
        }

    async def settle_commenters_partial(self, record_ids: list[str]) -> None:
        """Set ``commentersPartial`` on those of ``record_ids`` that store a ``commenterCount``, from what is stored: a
        count that differs from the record's commenter edges leaves a commenter without an edge. No source is read. It
        may also count another org's member, which reads as partial here: a lower bound said too often, never too
        rarely. A commenters write can land between the reads and the write, so a record marked settled is read again
        after it, and one whose count or edges changed is marked partial: the safe side, until the next write settles
        it. The marks and that second read are one transaction: a second read that fails rolls a settled mark back, so
        it never outlives the check that had to confirm it. A failed read or write raises."""
        if not record_ids:
            return
        field = PARTIAL_MARK_OF[EntityRelations.COMMENTED_BY.value]
        async with self._sync_transaction(explicit=True) as tx_store:
            read = await _commenter_state(tx_store, record_ids)
            if not read:
                return
            ensure_written(
                await tx_store.batch_update_nodes(
                    [{"id": key, field: count != linked} for key, (count, linked) in read.items()],
                    CollectionNames.RECORDS.value,
                ),
                "the commenter marks of a backfill page",
            )
            settled = [key for key, (count, linked) in read.items() if count == linked]
            if not settled:
                return
            after = await _commenter_state(tx_store, settled)
            changed = [key for key in settled if after.get(key) != read[key]]
            if changed:
                ensure_written(
                    await tx_store.batch_update_nodes([{"id": key, field: True} for key in changed],
                                                      CollectionNames.RECORDS.value),
                    "the commenter marks of a backfill page",
                )

    async def mark_partial(self, record_ids: list[str], role: EntityRelations) -> None:
        """Mark ``record_ids``' ``role`` edges a lower bound (``PARTIAL_MARK_OF``) before a backfill reads them: one it
        cannot read, or that the source has changed since, stays marked until a write settles it. A failed write raises."""
        if record_ids:
            ensure_written(
                await self.data_store_provider.graph_provider.batch_update_nodes(
                    [{"id": i, PARTIAL_MARK_OF[role.value]: True} for i in record_ids], CollectionNames.RECORDS.value,
                ),
                "the partial marks of a backfill page",
            )

    async def commenters_backfilled(self, connector_id: str) -> bool:
        """Whether the connector's commenter backfill has passed every record it had stored. A failed read raises."""
        app = await self.data_store_provider.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, raise_on_error=True,
        )
        return (app or {}).get(COMMENTERS_BACKFILLED_FIELD) == COMMENTERS_BACKFILL_VERSION

    async def mark_commenters_backfilled(self, connector_id: str) -> None:
        """Stamp the connector node: every record it had stored has its commenters read, or was written by a sync that
        reads them. A failed write raises."""
        ensure_written(
            await self.data_store_provider.graph_provider.update_node(
                connector_id, CollectionNames.APPS.value, {COMMENTERS_BACKFILLED_FIELD: COMMENTERS_BACKFILL_VERSION},
            ),
            f"the commenter backfill stamp of connector {connector_id}",
        )

    async def _relink_people_after_share_change(self, record: Record) -> None:
        """A share or unshare reaches a connector as a permission change only, so the people the record names are
        rewritten after its grants. In a transaction of their own, so a failure cannot roll the grant change back,
        an unshare least. It is still raised: the connector then fails the item and holds its checkpoint, so the
        change is read, and the people written, again."""
        async with self._sync_transaction() as tx_store:
            await self._handle_record_people(record, tx_store)

    async def _write_content_edges(
        self, record: Record, tx_store: TransactionStore, *, may_have_edges: bool,
    ) -> None:
        """The edges a record's own content implies: links, people, mentions."""
        # Handle related external records (issue links, project links, FK relations, etc.)
        # For TicketRecord, ProjectRecord, SQLTableRecord and SQLViewRecord, ALWAYS call this
        # to clean up stale link edges even when related_external_records is empty (handles removed links)
        # A MessageRecord's links are pasted addresses, and a PullRequestRecord's
        # are the addresses and issue keys in its text (see record_links), as are
        # a WebpageRecord's (a page body). An edit can remove one, so they are
        # always cleaned up as well.
        # None, unlike [], means the connector did not read the record's links on
        # this save (a Slack reindex, a Jira issue stored closed after its build
        # failed): its link edges are kept as they are.
        if isinstance(record, _LINK_HOLDER_TYPES) and record.related_external_records is not None:
            await self._handle_related_external_records(record, record.related_external_records, tx_store)

        # Edges to the members a ticket, project, mail, comment, pull request
        # or deal names (ASSIGNED_TO, AUTHORED_BY, ADDRESSED_TO, ...).
        await self._handle_record_people(record, tx_store, may_have_edges=may_have_edges)

        # Create message entity relation edges (MENTIONED_IN, INVOLVED_IN) if record is a MessageRecord
        if isinstance(record, MessageRecord):
            await self._handle_message_entity_edges(record, tx_store)

    async def _process_record(
        self,
        record: Record,
        permissions: list[Permission],
        tx_store: TransactionStore,
        moved_virtual_record_ids: list[tuple[str, str | None]] | None = None,
        *,
        publishes_event: bool = True,
        pre_old_path: object = _NO_OLD_PATH,
        narrowed_connectors: set[str] | None = None,
        permissions_fetched: bool = False,
        replace_permissions: bool = False,
        content_changed: bool = False,
        title_changes: dict[str, Record] | None = None,
        deindex: DeindexScope | None = None,
    ) -> tuple[Record | None, list[PendingMove]]:
        """Upsert a record and its edges (see ``_process_record_body``). A record that names an access
        group (``Record.access_group_external_id``) takes its access from that group alone (see
        ``_apply_access_group``), and no state between two statements is wider than the old one or
        the new one."""
        # Before anything stored is read: what is read here is written back.
        await tx_store.lock_stored_records([record], self.org_id or record.org_id)
        body = functools.partial(
            self._process_record_body, record, permissions, tx_store, moved_virtual_record_ids,
            publishes_event=publishes_event, pre_old_path=pre_old_path, narrowed_connectors=narrowed_connectors,
            permissions_fetched=permissions_fetched, replace_permissions=replace_permissions,
            content_changed=content_changed, title_changes=title_changes,
            deindex=deindex,
        )
        if await self.skips_permission_writes(record.connector_id):
            # Unlicensed: the record's access stays as stored. Its stored access group is kept and counted as seen (no
            # access-group edge is written or removed), the stored rule replaces the payload's, and body() writes the
            # content and placement only (its inherit and share edges are skipped too).
            if record.connector_name in ACCESS_GROUP_CONNECTORS and isinstance(record, TicketRecord):
                record.access_group_external_id = None
                await self._keep_access_group(record, tx_store)
            stored = await tx_store.get_record_by_external_id(
                connector_id=record.connector_id, external_id=record.external_record_id
            )
            if stored is not None:
                record.access_rule = stored.access_rule
            return await body()
        if record.access_group_external_id is None and record.connector_name in ACCESS_GROUP_CONNECTORS \
                and isinstance(record, TicketRecord):
            await self._keep_access_group(record, tx_store)
        group = record.access_group_external_id
        if not isinstance(group, str):
            return await body()
        final_rule = record.access_rule
        stored = (
            await tx_store.get_record_by_external_id(connector_id=record.connector_id, external_id=record.external_record_id)
            if group or final_rule == AccessRule.RESTRICTED else None
        )
        # A record stored RESTRICTED (a copy of its level's holders, inheriting what it is filed under) is
        # written closed until its access edges are in place, and gets its final rule then. One that ends
        # RESTRICTED is closed before its edges change: stored STRICT, it may inherit its group, and until the
        # rule is written that group's readers would read it without a grant of their own.
        held_closed = stored is not None and stored.access_rule == AccessRule.RESTRICTED and final_rule != AccessRule.RESTRICTED
        if held_closed:
            record.access_rule = AccessRule.RESTRICTED
        elif (stored is not None and stored.access_rule != AccessRule.RESTRICTED and final_rule == AccessRule.RESTRICTED
              and not record.is_placeholder):
            await tx_store.batch_update_nodes(
                [{"_key": stored.id, "accessRule": AccessRule.RESTRICTED.value}], CollectionNames.RECORDS.value
            )
        try:
            processed, moves = await body()
        finally:
            record.access_rule = final_rule
        # A stub takes its group too, unless it was written over the real record (which keeps its own).
        if processed is not None and (not record.is_placeholder or stored is None or stored.is_placeholder):
            await self._apply_access_group(record, tx_store)
            if held_closed:
                await tx_store.batch_update_nodes(
                    [{"_key": record.id, "accessRule": final_rule.value}], CollectionNames.RECORDS.value
                )
        return processed, moves

    async def _keep_access_group(self, record: Record, tx_store: TransactionStore) -> None:
        """A write that names no access group (an issue whose level could not be read this time) keeps
        the stored one, and its stored rule when it keeps its stored grants: handed back to what it is
        filed under, it would be read by everyone who reads that. Filed in another record group now, or
        back from the trash, it names none, and the edges to the old one go."""
        existing = await tx_store.get_record_by_external_id(connector_id=record.connector_id, external_id=record.external_record_id)
        if existing is None or not existing.record_group_id:
            return
        held = sorted({
            gid for edge in await tx_store.get_edges_from_node(
                f"{CollectionNames.RECORDS.value}/{existing.id}", CollectionNames.INHERIT_PERMISSIONS.value, raise_on_error=True,
            ) or []
            if (gid := _edge_group(edge, "_to")) and gid != existing.record_group_id
        })
        if not held:
            return
        if record.connector_id in self.__dict__.get("_permissions_skipped", ()):
            # Unlicensed: no access-group edge is removed, so whatever it holds stays as stored and counts as seen.
            for gid in held:
                self._note_full_sync_seen(record.connector_id, CollectionNames.RECORD_GROUPS.value, gid)
        elif in_connector_trash(existing):
            # Nothing followed who is in that group while the record was in the trash. It comes back closed, as a new
            # issue whose level could not be read is, until a sync reads the level.
            record.access_group_external_id, record.access_rule = "", AccessRule.RESTRICTED
            return
        if record.external_record_group_id:
            filed = await tx_store.get_record_group_by_external_id(
                connector_id=record.connector_id, external_id=record.external_record_group_id)
            if filed is None or filed.id != existing.record_group_id:
                record.access_group_external_id = ""
                return
        group = await tx_store.get_record_group_by_id(held[0])
        if group is None:
            return
        # Not written by a sync that could not read its level: unseen, a full sync's unlink would drop its grants.
        self._note_full_sync_seen(record.connector_id, CollectionNames.RECORD_GROUPS.value, group.id)
        record.access_group_external_id = group.external_group_id
        if not record.rewrite_permissions:
            record.access_rule = existing.access_rule

    async def _apply_access_group(self, record: Record, tx_store: TransactionStore) -> None:
        """Make the record inherit its access group and no other record group, and hang under it, beside
        where it is filed (which it no longer inherits). Edges to any other group it took its access from
        before are removed. A group that is not there is an error: the record stays as written."""
        records, groups = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value
        wanted: str | None = None
        if record.access_group_external_id:
            group = await tx_store.get_record_group_by_external_id(
                connector_id=record.connector_id, external_id=record.access_group_external_id
            )
            if group is None:
                raise AccessGroupMissing(
                    f"record {record.id}: its access group {record.access_group_external_id!r} is not in the graph"
                )
            wanted = group.id
        own = record.record_group_id
        node = f"{records}/{record.id}"
        # Its own group is inherited only when it names no access group (that edge is _link_record_to_group's).
        inherits = [
            gid for edge in await tx_store.get_edges_from_node(
                node, CollectionNames.INHERIT_PERMISSIONS.value, raise_on_error=True) or []
            if (gid := _edge_group(edge, "_to")) and gid != wanted and (gid != own or wanted)
        ]
        if wanted is None and not inherits:
            return
        # The hierarchy edges go first: the walk admits along them, so an inherit edge left alone admits nothing.
        for edge in await tx_store.get_edges_to_node(node, CollectionNames.NODE_RELATIONS.value, raise_on_error=True) or []:
            gid = _edge_group(edge, "_from")
            if gid and gid != wanted and gid != own:
                await tx_store.delete_edge(gid, groups, record.id, records, CollectionNames.NODE_RELATIONS.value)
        for gid in inherits:
            await tx_store.delete_inherit_permissions_relation_record_group(record.id, gid)
        if wanted is None:
            return
        await tx_store.create_inherit_permissions_relation_record_group(record.id, wanted)
        await self._create_hierarchy_edge(tx_store, wanted, groups, record.id, records)

    async def _process_record_body(
        self,
        record: Record,
        permissions: list[Permission],
        tx_store: TransactionStore,
        moved_virtual_record_ids: list[tuple[str, str | None]] | None = None,
        *,
        publishes_event: bool = True,
        pre_old_path: object = _NO_OLD_PATH,
        narrowed_connectors: set[str] | None = None,
        permissions_fetched: bool = False,
        replace_permissions: bool = False,
        content_changed: bool = False,
        title_changes: dict[str, Record] | None = None,
        deindex: DeindexScope | None = None,
    ) -> tuple[Record | None, list[PendingMove]]:
        """Upsert a record and its edges.

        ``content_changed``: the caller says the content changed (a content
        update), whatever the revision says.

        ``deindex``: the records of a sync write that an indexing filter change now leaves out (see
        ``indexing_off_deindex``); such a record is de-indexed instead of keeping its stored outcome.

        ``title_changes`` collects, by id, the records whose name or group this call
        created or changed; the caller publishes them once its transaction commits
        (see :meth:`_publish_record_titles`).

        ``narrowed_connectors``: see :meth:`_link_record_to_group`.

        ``permissions_fetched``: *permissions* is the list the connector read
        from the source for this record, not an empty or partial list from a
        metadata or content update. Only such a call may replace the record's
        permission edges during a full sync.

        ``moved_virtual_record_ids`` collects the VRIDs whose record-group
        membership actually changed. It is an out-parameter rather than a return
        value because three callers already depend on the ``Record | None``
        return; they publish the collected ids *after* their transaction
        commits (see :meth:`_publish_membership_sync`).

        Returns ``(None, [])`` when nothing is written: a new file no one
        searches for (an Office lock file, Thumbs.db, ...) is not stored, and a
        record in the trash or owned elsewhere is left as it is.
        """
        self.logger.debug(f"Processing record: {record.record_name} ({record.id})")
        existing_record = await tx_store.get_record_by_external_id(connector_id=record.connector_id,
                                                                   external_id=record.external_record_id)
        if _owned_elsewhere(existing_record, self.org_id):
            self.logger.error(
                "Skipping %s (%s): its external id resolves to a record of another org",
                record.record_name, existing_record.id,
            )
            return _not_stored(record, SkipReason.OWNED_ELSEWHERE)
        if existing_record is not None:
            self._keep_the_stored_text_mime(record, existing_record)
        if record.is_placeholder:
            # Stubs are never published, so a stub left at the model's QUEUED
            # default (connector placeholder sweeps) would stay QUEUED forever.
            # Set before the trash restore, which decides from this status.
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        stored_under_its_id = False
        same_id: dict | None = None
        if existing_record is None:
            # A rename can arrive under a new external id but reuse the id of the
            # record it renames; if that record is in the trash, upserting would
            # bring it back live.
            same_id = await tx_store.get_record_by_key(record.id, raise_on_error=True)
            stored_under_its_id = same_id is not None
            if same_id is not None and _owned_elsewhere(same_id, self.org_id, record.connector_id):
                # Upserting would overwrite another connector's or org's record.
                self.logger.error(
                    "Skipping %s (%s): its id belongs to a record of another connector or org",
                    record.record_name, record.id,
                )
                return _not_stored(record, SkipReason.OWNED_ELSEWHERE)
            if same_id is not None and not is_live_record(same_id):
                self.logger.debug(
                    "Skipping %s (%s): its id belongs to a record in the trash", record.record_name, record.id
                )
                return _not_stored(record, SkipReason.IN_TRASH)
            # Only a record not yet stored: one renamed onto such a name is still
            # updated, or it would keep its old parent and access edges.
            skip_reason = None if stored_under_its_id else _system_file_reason(record)
            if skip_reason:
                self.logger.debug(
                    "Not storing %s (%s): %s", record.record_name, record.external_record_id, skip_reason
                )
                return _not_stored(record, SkipReason.NOT_CONTENT)
        if existing_record is None:
            # One rule for every connector: a client's stamp or a guessed text/plain must not put a
            # new .log/.cfg on the old text path. A row stored under this id keeps its mime.
            stored_mime = (
                same_id.get("mimeType") if isinstance(same_id, dict) else getattr(same_id, "mime_type", None)
            )
            record.mime_type = file_types.mime_to_store(
                record.mime_type, record.record_name, stored_mime, existing=same_id is not None
            )
        restored_from_trash = reindex_restored = False
        if existing_record is not None and not is_live_record(existing_record):
            # A user's delete holds until the purge even though the source still
            # has the item. An item the connector deleted and the source has
            # again comes back, but only on a path that publishes an index event:
            # an item trashed before the trash kept vectors has none.
            reindex_restored = self._trash_outcome(record, existing_record, publishes_event=publishes_event)
            if reindex_restored is None:
                self.logger.debug(
                    "Skipping %s (%s): it is in the trash (deleted by %s)",
                    record.record_name,
                    existing_record.id,
                    getattr(existing_record.delete_source, "value", existing_record.delete_source),
                )
                return _not_stored(record, SkipReason.IN_TRASH)
            restore: dict = {"id": existing_record.id}
            if reindex_restored:
                # In the restore's own write, which commits on its own on Neo4j: if this
                # upsert fails later, the stranded sweep finds the record and indexes it,
                # where a stored COMPLETED would keep it out of search with no vectors.
                # The sweep passes over a row with both md5Checksum and virtualRecordId as
                # a duplicate behind a twin, so the checksum goes (indexing works it out
                # again from the content); virtualRecordId stays for old citations.
                restore["set"] = {
                    "indexingStatus": ProgressStatus.NOT_STARTED.value,
                    "queuedAtTimestamp": get_epoch_timestamp_in_ms(),
                    "md5Checksum": None,
                }
            if replace_permissions and not await self.skips_permission_writes(record.connector_id):
                # Its access is written anew below. On Neo4j without transactions the restore commits on its own, so
                # what the record had goes first: a save that ends here leaves it to nobody until the next one.
                await tx_store.replace_edges_to(
                    existing_record.id, CollectionNames.RECORDS.value, [], CollectionNames.PERMISSION.value
                )
                # Not of a record that may have an access group: _apply_access_group takes the old one off with its place in
                # the list, and a later save that cannot read the group keeps the stored one (_keep_access_group).
                if record.access_group_external_id is None and await self._drop_inherit_edges(tx_store, existing_record.id) \
                        and narrowed_connectors is not None:
                    narrowed_connectors.add(record.connector_id)
            restored = await tx_store.restore_records([restore], existing_record.delete_batch_id)
            if restored != [existing_record.id]:
                raise RuntimeError(f"Could not bring record {existing_record.id} back from the trash")
            existing_record = existing_record.model_copy(update={"is_deleted": False})
            if reindex_restored:
                # The upsert below writes the source's checksum back, and the row it
                # leaves is what the sweep sees if the index event is then lost.
                record.md5_hash = None
            restored_from_trash = True
            platform_events.emit("record.restored", source=DeleteSource.CONNECTOR.value, count=1)
            self.logger.debug(
                "Restoring %s (%s) from the trash: the source has it again", record.record_name, existing_record.id
            )

        # A record is written into the org this processor serves, whatever the
        # caller set; a processor with no org (reindex only) keeps the caller's.
        if self.org_id:
            if record.org_id and record.org_id != self.org_id:
                self.logger.warning(
                    "Record %s (%s) named org %s; writing it to %s",
                    record.record_name, record.id, record.org_id, self.org_id,
                )
            record.org_id = self.org_id

        old_path: str | None = None
        if existing_record is not None:
            if pre_old_path is not _NO_OLD_PATH:
                old_path = pre_old_path
            else:
                storage_cleanup = self._get_storage_cleanup()
                if storage_cleanup:
                    try:
                        old_path = await storage_cleanup.build_record_path(
                            existing_record, transaction=tx_store.txn
                        )
                    except Exception as e:
                        if self._must_propagate(e, tx_store):
                            raise
                        self.logger.warning(
                            "Failed to capture old path for record %s: %s",
                            existing_record.id, str(e),
                        )

        # KB / Collections records anchor directly to their apps doc, not a recordGroup.
        # Prepare record group BEFORE saving (so record_group_id is included in first save)
        record_group_id = (
            None
            if record.origin == OriginTypes.UPLOAD
            else await self._handle_record_group(record, tx_store)
        )

        # Counted now, folded into the run only when this transaction commits.
        if outcome := _write_outcome(
            record, existing_record, restored=restored_from_trash, renamed=stored_under_its_id,
        ):
            _stats_sink().records[outcome] += 1
        _collect_record_change(record, outcome)
        if existing_record is None:
            # A brand-new record must be stored NOT_STARTED, not the model's
            # QUEUED default. `_mark_queued_after_publish` is a CAS from
            # NOT_STARTED that runs only for records whose event was acked --
            # that is the whole guard against "marked QUEUED for an event that
            # never published". Persisting QUEUED here made that CAS a no-op,
            # so a failed publish left the record QUEUED with no event behind
            # it and nothing to ever pick it up (observed: 10 connector records
            # stuck QUEUED for hours after a Redis outage). Only the default is
            # remapped; a status a connector set deliberately (AUTO_INDEX_OFF,
            # COMPLETED for KB folders, ...) is kept.
            record.indexing_status = self._new_record_status(record.indexing_status)
            if record._replacing_content_rev is not None:
                # The file was deleted meanwhile: an earlier attempt may have kept fields of the row that is gone.
                record.indexing_status, record._left_as_stored = ProgressStatus.NOT_STARTED.value, ()
            if not stored_under_its_id and record.origin != OriginTypes.UPLOAD:
                # A new record's vectors are its own: a virtualRecordId chosen by the
                # caller would serve another record's indexed content under this one.
                record.virtual_record_id = None
            carried_from_same_id = False
            if (
                isinstance(same_id, dict)
                and record.origin != OriginTypes.UPLOAD
                and same_id.get("indexingStatus") == ProgressStatus.COMPLETED.value
                and record.external_revision_id
                and record.external_revision_id == same_id.get("externalRevisionId")
                # A move to another group must reindex: the vectors carry the group ids.
                and record.external_record_group_id == same_id.get("externalGroupId")
                # A rename to another file type needs a new parse of the same bytes.
                and not self._file_type_changed(record, renamed := Record.from_arango_base_record(same_id))
            ):
                # A move or rename that kept its record id and content is already indexed;
                # its vectors stay keyed by the stored virtualRecordId.
                self._preserve_indexing_state(record, renamed)
                record.virtual_record_id = record.virtual_record_id or renamed.virtual_record_id
                self._carry_insert_only_fields(record, renamed)
                carried_from_same_id = True
            elif publishes_event:
                self._stamp_queued_at(record)
            if isinstance(same_id, dict) and not carried_from_same_id:
                # Stored under this id (a rename or move that changes the revision): the store keeps its date and id, so
                # the record handed on does too.
                self._carry_insert_only_fields(record, SimpleNamespace(
                    created_at=same_id.get("createdAtTimestamp"),
                    incarnation_id=same_id.get("incarnationId"),
                    is_placeholder=bool(same_id.get("isPlaceholder")),
                ))
            # Stored under this id (a rename or move): its pair stays only for the same revision, as for any write.
            carry_version_time(record, same_id if isinstance(same_id, dict) else None)
            # Not stored under this id either: the ArangoDB store inserts first (one call), and a wrong guess only costs a patch.
            record._known_new = not stored_under_its_id
            await self._handle_new_record(record, tx_store)
        else:
            record.id = existing_record.id
            self._carry_insert_only_fields(record, existing_record)
            # Connectors that track their own version pass a non-zero value; fill
            # it in for those that leave it at the default (GitLab, Jira) so the
            # stored version isn't pinned at 0 forever. Bump only on a real
            # content change, so a metadata-only refresh doesn't inflate it.
            # Placeholders are not content versions: stub backfills keep the stored
            # value, and stub→real is the first genuine record (version 0).
            if record.version == 0:
                if record.is_placeholder:
                    record.take_from_stored("version", existing_record.version)
                elif not existing_record.is_placeholder:
                    record.take_from_stored("version", existing_record.version + (
                        1
                        if record.external_revision_id
                        != existing_record.external_revision_id
                        else 0
                    ))
            # Only fall back to the stored weburl when the incoming record
            # doesn't carry one. Overwriting unconditionally would:
            #   (a) revert renames / moves where the connector re-saves
            #       the new URL on every sync, and
            #   (b) leave a placeholder's empty `weburl=""` in place when
            #       the real parent record arrives to fill it in.
            deindexes = (
                deindex is not None and record.origin != OriginTypes.UPLOAD and not reindex_restored
                and deindex.applies(
                    record, existing_record.indexing_status, existing_record.virtual_record_id,
                    indexed_statuses=INDEXING_OUTCOME_STATUSES | INDEXING_PENDING_STATUSES,
                )
            )
            if deindexes and deindex.dry_run:
                deindex.would += 1
                deindexes = False
            if deindexes:
                # The save writes AUTO_INDEX_OFF; the event's handler removes the index and detaches the virtual record id.
                deindex.add(record, existing_record.virtual_record_id)
                keeps_stored_indexing = False
                record.indexing_status = self._new_record_status(record.indexing_status)
            else:
                # The stored row is a base Record (no role): read the role only for an unchanged file that R3 may re-index.
                stored_role = (
                    await tx_store.get_code_file_role(existing_record.id)
                    if not self._content_changed(record, existing_record) and self._reads_stored_role(record, existing_record)
                    else None
                )
                saved = self._saved_indexing(
                    record, existing_record, reindex_restored=reindex_restored,
                    publishes_event=publishes_event, content_changed=content_changed, stored_role=stored_role,
                )
                keeps_stored_indexing = saved.keeps
                if keeps_stored_indexing and record.origin != OriginTypes.UPLOAD:
                    # Indexing owns these fields and, with nothing to re-index, may
                    # never write them again: left at the model defaults the upsert
                    # would erase them. They come from this row, the one whose status
                    # decides the skip.
                    self._preserve_indexing_state(record, existing_record)
                elif keeps_stored_indexing and not reindex_restored:
                    # The kept status and its reason belong together: an upsert of None would erase it.
                    record.take_from_stored("reason", existing_record.reason)
                record.take_from_stored("indexing_status", saved.status)
                record._left_as_stored = self._left_by_a_replaced_file(record, existing_record)
            if not record.weburl:
                record.take_from_stored("weburl", existing_record.weburl)
                # The stored link keeps its stored visibility: a record sent without a link must not show a hidden one.
                record.take_from_stored("hide_weburl", record.hide_weburl or existing_record.hide_weburl)
            # Same fall-back rule for source timestamps: connectors whose source
            # exposes no cheap per-item dates (e.g. git blobs) send None and
            # backfill them later out-of-band. The Neo4j upsert is `SET n +=`,
            # where a null-valued key DELETES the stored property — without this
            # carry-forward every re-sync silently erased the backfilled dates.
            if record.source_created_at is None:
                record.take_from_stored("source_created_at", existing_record.source_created_at)
            if record.source_updated_at is None:
                record.take_from_stored("source_updated_at", existing_record.source_updated_at)
            # A version time stays only with the revision it was read for.
            carry_version_time(record, existing_record)
            # The code edge build re-resolves every file stamped since its last
            # run. A full code sync re-saves every file, so a fresh stamp on
            # unchanged ones turned each resync into a whole-repo build. The
            # path is part of the external id, so an equal revision means the
            # same content at the same path.
            if (
                record.record_type in (RecordType.CODE_FILE, RecordType.CODE_FILE.value)
                and record.external_revision_id
                and record.external_revision_id == existing_record.external_revision_id
                and existing_record.updated_at is not None
                and not existing_record.is_placeholder
                and not restored_from_trash
            ):
                record.updated_at = existing_record.updated_at
            # A real record replacing a stub promotes it out of placeholder state.
            # Set explicitly so we don't depend on batch_upsert overwrite-vs-merge semantics.
            if existing_record.is_placeholder and not record.is_placeholder:
                record.is_placeholder = False
            if publishes_event and not keeps_stored_indexing:
                self._stamp_queued_at(record, existing_record, start=restored_from_trash)
            if (
                record.external_revision_id == existing_record.external_revision_id
                and record.is_placeholder
                and not (record.rewrite_permissions or record.access_rule == AccessRule.RESTRICTED)
            ):
                # The record is upserted below whether or not its content changed,
                # so a changed restriction reaches the node without a content edit.
                # A stub carries no ACL and must not reset a real record's rule, unless it
                # knows its source restriction (a rewrite, or RESTRICTED) and so corrects it.
                record.access_rule = existing_record.access_rule
            if restored_from_trash and reindex_restored:
                record.take_from_stored("indexing_status", saved.final_status)
                self._stamp_queued_at(record, existing_record, start=True)

        if narrowed_connectors is not None and existing_record is not None and _leaves_its_parent(record, existing_record):
            narrowed_connectors.add(record.connector_id)

        parent_in_other_group = False
        parent_outside_group = False
        if record.origin != OriginTypes.UPLOAD:
            placement = await self._handle_parent_record(record, tx_store, existing_record)
            parent_in_other_group = placement.permissions_from_group
            parent_outside_group = placement.parent_outside_group

        # Link record to group AFTER saving (when record.id is available for edges)
        if (
            record_group_id
            or record.shared_with_me_record_group_ids
            or self._leaves_for_unstored_group(record, record_group_id, existing_record)
        ):
            moved = await self._link_record_to_group(
                record, record_group_id, tx_store, existing_record, narrowed_connectors,
                parent_in_other_group=parent_in_other_group,
                parent_outside_group=parent_outside_group,
                stored_under_its_id=stored_under_its_id,
            )
            # Only an *existing* record has points to refresh, and only its
            # stored VRID identifies them — a connector-supplied record carries
            # none, since the VRID is minted during indexing.
            if (
                moved
                and moved_virtual_record_ids is not None
                and existing_record is not None
                and existing_record.virtual_record_id
            ):
                # Deliberately not gated on the revision being unchanged. That
                # looked like a way to skip work a reindex would redo, but the
                # paths which drop the indexing publish (AUTO_INDEX_OFF, and a
                # metadata-only update) also change the revision — so gating on
                # it suppressed the refresh precisely where nothing else would
                # ever recompute membership. A duplicate refresh is idempotent
                # and cheap; a missing one is invisible until someone notices a
                # record has stopped coming back.
                moved_virtual_record_ids.append(
                    (existing_record.virtual_record_id, record.connector_id)
                )

        # Create a edge between the record and the parent record if it doesn't exist and if parent_record_id is provided
        if record.origin == OriginTypes.UPLOAD:
            # KB records anchor to apps/<kbId> (belongsTo + inheritPermissions) and
            # nest under a parent folder by its _key.
            await self._link_kb_record_to_app(record, tx_store)
            if existing_record is None:
                if record.parent_external_record_id:
                    await tx_store.create_record_relation(
                        record.parent_external_record_id,
                        record.id,
                        RecordRelations.PARENT_CHILD.value,
                    )
                else:
                    # A root item has no parent folder, so the App is its hierarchy
                    # parent; without this edge the descent from a KB finds nothing.
                    await self._create_hierarchy_edge(
                        tx_store,
                        record.connector_id,
                        CollectionNames.APPS.value,
                        record.id,
                        CollectionNames.RECORDS.value,
                    )

        # Handle updated record AFTER parent edges are repointed so that
        # build_record_path (which walks PARENT_CHILD edges) sees the new
        # ancestor chain when computing the storage move destination.
        pending_moves: list[PendingMove] = []
        if existing_record is not None:
            pending_moves = await self._handle_updated_record(record, existing_record, tx_store, old_path)

        # The edges below come from what the record says: its links, the people
        # it names, who it mentions. A placeholder says none of that, and one
        # saved over the real record (an ancestor backfill racing the record's
        # own sync) would replace the real record's edges with nothing.
        if not record.is_placeholder:
            await self._write_content_edges(record, tx_store, may_have_edges=existing_record is not None)
        # Create a edge between the base record and the specific record if it doesn't exist - isOfType - File, Mail, Message

        # A full sync no longer deletes permission edges before it starts, so the
        # first time it writes a record's fetched permissions they replace the
        # stored ones, not add to them: a principal that lost access at the
        # source loses it here. Later writes in the same sync add, as before,
        # since some connectors see one record more than once and list part of
        # its permissions each time. A metadata or content update carries no
        # permissions (or a single fallback grant) and must leave them alone.
        # The write that brings a record back from the trash replaces them in any
        # sync, even when it only adds (`adds_permissions`): nothing followed its
        # sharing there, so one revoked meanwhile would come back with it.
        # replace_permissions is the caller's full list, including none, so a
        # record that only inherits can drop grants an earlier sync wrote.
        replace = replace_permissions or (
            permissions_fetched
            and existing_record is not None
            and (
                restored_from_trash
                or (
                    not record.adds_permissions
                    and self._first_full_sync_visit(record.connector_id, PERMISSIONS_REWRITTEN, record.id)
                )
            )
        )
        await self._handle_record_permissions(record, permissions, tx_store, replace=replace)
        if permissions_fetched and not record.adds_permissions:
            # Added grants replaced nothing: the first whole list this sync reads still has to.
            self._note_full_sync_seen(record.connector_id, PERMISSIONS_REWRITTEN, record.id)
        self._note_record_access(record, listed=permissions_fetched or replace_permissions)
        self._note_full_sync_seen(record.connector_id, CollectionNames.RECORDS.value, record.id)
        self._note_full_sync_seen(record.connector_id, CollectionNames.RECORD_GROUPS.value, record_group_id)
        self._note_sync_progress(
            record, existing_record, restored_from_trash=restored_from_trash, content_changed=content_changed
        )
        #Todo: Check if record is updated, permissions are updated or content is updated
        #if existing_record:


        if title_changes is not None and self._title_event_due(
            record, existing_record, restored=restored_from_trash
        ):
            title_changes[record.id] = record
        return record, pending_moves

    async def _reset_indexing_status_to_queued(self, record_id: str, tx_store: TransactionStore) -> None:
        """
        Reset indexing status to QUEUED before sending update/reindex events.
        Only skips if status is already QUEUED.
        """
        try:
            # Get the record — get_record_by_key delegates to get_document which returns a raw dict
            record = await tx_store.get_record_by_key(record_id)
            if not record:
                self.logger.warning(f"Record {record_id} not found for status reset")
                return
            # The document uses camelCase keys (indexingStatus), not snake_case attributes
            current_status = record.get("indexingStatus")
            if current_status == ProgressStatus.QUEUED.value:
                self.logger.debug(f"Record {record_id} already has status {current_status}, skipping reset")
                return
            # Only the status, the clock the stranded sweep ages it from and the reason: re-upserting the whole stored document would make strict validation see every legacy key.
            # The old reason goes: a queued record shows its reason, and an earlier attempt's would read as why it waits now.
            await tx_store.batch_update_nodes(
                [{"_key": record_id, "indexingStatus": ProgressStatus.QUEUED.value, "queuedAtTimestamp": get_epoch_timestamp_in_ms(), "reason": None}],
                CollectionNames.RECORDS.value,
            )
            self.logger.debug(f"Reset record {record_id} status from {current_status} to QUEUED")
        except Exception as e:
            if self._must_propagate(e, tx_store):
                raise
            # Log but don't fail the main operation if status update fails
            self.logger.error(f"Failed to reset record {record_id} to QUEUED: {str(e)}")

    async def _mark_queued_after_publish(self, record_ids: list[str]) -> None:
        """
        Promote records to QUEUED once their events are on the topic.

        Must run after the publish, never before: a record marked QUEUED for an
        event that then fails to publish is stuck forever, since nothing consumes
        QUEUED. Running after opens the opposite risk — the indexing service may
        already have taken the record to IN_PROGRESS or COMPLETED — so the write is
        a compare-and-swap that simply loses if it is no longer NOT_STARTED. Losing
        is the correct outcome, not an error.
        """
        if not record_ids:
            return
        try:
            await self.data_store_provider.compare_and_set_indexing_status(
                record_ids,
                ProgressStatus.NOT_STARTED.value,
                ProgressStatus.QUEUED.value,
            )
        except Exception as e:
            # Never fail a publish over a status write; the records are already on the topic.
            self.logger.error(f"Failed to mark {len(record_ids)} record(s) QUEUED: {str(e)}")

    async def _snapshot_old_paths(
        self,
        records_with_permissions: list[tuple[Record, list[Permission]]],
        tx_store: TransactionStore,
    ) -> dict[str, str | None]:
        """Capture the storage path for every existing record BEFORE any
        graph mutations.  When multiple records in the same batch rename or
        reparent each other, computing old_path mid-loop would read a
        partially-mutated graph and return a path that doesn't match the
        actual blob location.

        Reads run sequentially: an ArangoDB stream transaction does not
        support overlapping requests on the same transaction id. A failed
        lookup fails the batch, as any other read in the transaction would.
        """
        storage_cleanup = self._get_storage_cleanup()
        if not storage_cleanup:
            return {}

        snapshot: dict[str, str | None] = {}
        for record, _ in records_with_permissions:
            existing = await tx_store.get_record_by_external_id(
                connector_id=record.connector_id,
                external_id=record.external_record_id,
            )
            if existing is None:
                continue
            try:
                snapshot[record.external_record_id] = await storage_cleanup.build_record_path(
                    existing, transaction=tx_store.txn,
                )
            except Exception as e:
                if self._must_propagate(e, tx_store):
                    raise
                self.logger.warning(
                    "Snapshot: failed to capture old path for %s: %s",
                    existing.id, str(e),
                )
                snapshot[record.external_record_id] = None
        return snapshot

    async def _after_slice_committed(
        self,
        records_to_publish: list[Record],
        pending_moves: list[PendingMove],
        moved_virtual_record_ids: list[tuple[str, str | None]],
        title_changes: dict[str, Record] | None = None,
        deindex_events: list[tuple[str, dict]] | None = None,
        *,
        published: bool = False,
        link_work: LinkWork | None = None,
    ) -> None:
        """Move the blobs, publish the indexing and de-index events (unless the slice's transaction carried them:
        ``published``), send the membership refreshes and run the link work of one committed slice of
        ``on_new_records``."""
        # Before the indexing events and for every record, AUTO_INDEX_OFF ones included:
        # the filters below are about whether there is anything to index.
        await self._publish_record_titles((title_changes or {}).values())
        # Only what the save asked to index: an unchanged record keeps its outcome or
        # its pending event, and a status the publish does not know is never re-sent.
        publishable = [record for record in records_to_publish if _requests_index_event(record)]
        if len(publishable) < len(records_to_publish):
            self.logger.debug(
                "Publishing indexing events for %d of %d saved records; the rest are unchanged, "
                "pending, not to be indexed or have nothing to index",
                len(publishable), len(records_to_publish),
            )

        await self._flush_pending_blob_moves(pending_moves)

        if publishable and published:
            await self._mark_queued_after_publish([r.id for r in publishable])
        elif publishable:
            acked = await self.messaging_producer.send_messages(
                _record_events_topic(len(publishable) + len(deindex_events or ())),
                [(record.id, self._record_event(record, "newRecord")) for record in publishable],
            )
            await self._mark_queued_after_publish(
                [r.id for r, ok in zip(publishable, acked) if ok]
            )

        if deindex_events and not published:
            acked = await self.messaging_producer.send_messages(_record_events_topic(len(publishable) + len(deindex_events or ())), deindex_events)
            lost = sum(1 for ok in acked if not ok)
            if lost:
                # Each such record stays AUTO_INDEX_OFF with its virtual record id set, which the next sync re-sends.
                self.logger.warning("deindex: %d of %d event(s) not published; the next sync retries them", lost, len(deindex_events))
                platform_events.emit("indexing_filter.records.deindexed", outcome="publish_failed", count=lost)

        await self._publish_membership_sync(moved_virtual_record_ids)
        if link_work:
            await self._run_link_work(link_work, trigger="slice")

    async def _write_records_slice(
        self,
        batch_slice: list[tuple[Record, list[Permission]]],
        narrowed_connectors: set[str],
        *,
        replace_permissions: bool,
    ) -> tuple[list[Record], list[PendingMove], list[tuple[str, str | None]], dict[str, Record], list[tuple[str, dict]], bool, LinkWork]:
        """Write one slice of records in one transaction; returns what to publish once it committed, whether its
        indexing events went out with the commit, and the link work it owes."""
        records_to_publish: list[Record] = []
        # Deliberately a separate list from records_to_publish: the publish
        # filters (AUTO_INDEX_OFF, internal, COMPLETED, KB folders,
        # placeholders) are about whether there is anything to *index*. A
        # COMPLETED, unchanged record that merely moved between groups is
        # exactly the case this exists for, and every one of those filters
        # would drop it.
        moved_virtual_record_ids: list[tuple[str, str | None]] = []
        title_changes: dict[str, Record] = {}
        pending_moves: list[PendingMove] = []
        await self.limit_if_licence_lapsed(record.connector_id for record, _ in batch_slice)
        # Before the transaction: it reads on its own connection.
        deindex = await load_deindex_scope(
            getattr(self.data_store_provider, "graph_provider", None), self.config_service, batch_slice, self.logger,
        )
        # The slice's link work runs once the slice is through (_after_slice_committed), not per record.
        with collecting_link_work() as link_work:
            async with self._drop_access_after(narrowed_connectors), self._sync_transaction(explicit=_SLICE_EXPLICIT) as store:
                records = [record for record, _ in batch_slice]
                # One lock for the slice, before any of it is read.
                await store.lock_stored_records(records, self.org_id or records[0].org_id)
                tx_store = lookups = await _BatchLookups.prefetched(store, records)
                # Per slice, not for the whole batch: the slices before this one
                # have moved their blobs, so the stored paths are where they are.
                old_path_map = await self._snapshot_old_paths(batch_slice, tx_store)
                for record, permissions in batch_slice:
                    pre_old_path = old_path_map.get(
                        record.external_record_id, _NO_OLD_PATH,
                    )
                    replace = replace_permissions or bool(record.rewrite_permissions)
                    processed_record, moves = await self._process_record(
                        record, permissions, tx_store, moved_virtual_record_ids,
                        pre_old_path=pre_old_path,
                        narrowed_connectors=narrowed_connectors,
                        permissions_fetched=True,
                        replace_permissions=replace,
                        title_changes=title_changes,
                        deindex=deindex,
                    )
                    pending_moves.extend(moves)

                    if processed_record:
                        records_to_publish.append(processed_record)
                await lookups.flush()      # the entity-relations writes it held back, before the commit
                # shortcut: a slice that moves stored files publishes after the commit and the moves, as before, so indexing finds them
                # moved (lost to a crash in between, until the stranded-record sweep); upgrade if the moves become part of the transaction.
                deindex_events = deindex.events if deindex is not None else []
                slice_events = [
                    (r.id, self._record_event(r, "newRecord")) for r in records_to_publish if _requests_index_event(r)
                ] + deindex_events
                # a user's reindex that found changed content lands here: a small one keeps its priority
                published = not pending_moves and await self._publish_with_commit(store, slice_events, _record_events_topic(len(slice_events)))
        if deindex is not None and (deindex.events or deindex.would):
            outcome = "deindexed" if deindex.events else "dry_run"
            count = len(deindex.events) or deindex.would
            self.logger.debug("deindex records=%d dry_run=%s", count, outcome == "dry_run")
            platform_events.emit("indexing_filter.records.deindexed", outcome=outcome, count=count)
        # Committed: the slice may have rewritten its records' grants, and a saved verdict on them must not wait for
        # the end of the sync to stop being used.
        await notify_connector_slice_committed((record.connector_id for record, _ in batch_slice), self.org_id or None)
        return records_to_publish, pending_moves, moved_virtual_record_ids, title_changes, deindex_events, published, link_work

    def _quarantine_record(self, record: Record, error: SchemaValidationError) -> None:
        """Skip a record whose write the schema refused: it cannot succeed on a re-run."""
        self._report_schema_rejection(error)
        _stats_sink().records[RecordOutcome.FAILED] += 1
        self.logger.error(
            "Record %s quarantined, skipped: write rejected by schema validation (collection=%s)",
            record.id, error.collection,
        )

    @overload
    async def on_new_records(
        self,
        records_with_permissions: list[tuple[Record, list[Permission]]],
        *,
        replace_permissions: bool = ...,
        report: Literal[False] = ...,
        sent_again_if_failed: bool = ...,
    ) -> list[Record]: ...

    @overload
    async def on_new_records(
        self,
        records_with_permissions: list[tuple[Record, list[Permission]]],
        *,
        replace_permissions: bool = ...,
        report: Literal[True],
        sent_again_if_failed: bool = ...,
    ) -> SavedRecords: ...

    # Its timeouts are retried slice by slice below, so the decorator does not run the whole call again on one.
    @retry_on_deadlock(timeout_attempts=1)
    async def on_new_records(
        self,
        records_with_permissions: list[tuple[Record, list[Permission]]],
        *,
        replace_permissions: bool = False,
        report: bool = False,
        sent_again_if_failed: bool = False,
    ) -> list[Record] | SavedRecords:
        """Returns the records it saved: written, or found already up to date. A record it
        quarantined (schema rejection) or skipped (in the trash, owned elsewhere, not content)
        is left out, so a caller that removes what a record replaces keeps it for those.

        With ``report``, returns ``SavedRecords``, which also names the quarantined records: a
        caller that must not keep serving what such a record would have replaced can tell it from
        one skipped on purpose.

        ``sent_again_if_failed``: the caller sends the records again one by one when this call
        raises, so none of them is counted failed here."""
        # Records this attempt committed or quarantined: the rest count failed if it fails for good.
        settled = 0
        saved: list[Record] = []
        quarantined: list[str] = []

        def answer() -> list[Record] | SavedRecords:
            return SavedRecords(saved, quarantined) if report else saved

        try:
            if not records_with_permissions:
                self.logger.warning("on_new_records received an empty list; skipping processing.")
                return answer()

            narrowed_connectors: set[str] = set()
            # After a timeout the rest of the call goes in the halved slices: smaller transactions hold fewer
            # locks for less time, and the next slice would meet the same contention.
            size = _RECORDS_PER_TRANSACTION
            start = 0
            retried = False
            # A slice the schema refused is written again one record per transaction up to here, through this
            # loop, so a timeout on one of those records is retried as on any slice.
            one_by_one_until = 0
            # Conflicts in a row that the record at ``start`` lost alone.
            lost_alone = 0
            while start < len(records_with_permissions):
                slice_size = 1 if start < one_by_one_until else size
                batch_slice = records_with_permissions[start:start + slice_size]
                try:
                    with retries_timeouts(explicit=_SLICE_EXPLICIT), (
                        retried_transaction_timeout() if retried else contextlib.nullcontext()
                    ):
                        written = await self._write_records_slice(
                            batch_slice, narrowed_connectors, replace_permissions=replace_permissions,
                        )
                    # Right after the commit: a step that can raise must not come between.
                    settled += len(batch_slice)
                except SchemaValidationError as e:
                    if len(batch_slice) == 1:
                        self._quarantine_record(batch_slice[0][0], e)
                        quarantined.append(batch_slice[0][0].id)
                        settled += 1
                        start += 1
                        retried = False
                        lost_alone = 0
                        continue
                    # A permanent rejection must not hold the other records of the slice
                    # (or, through an unadvanced checkpoint, every later sync) hostage:
                    # redo the slice one record per transaction and quarantine the bad ones.
                    one_by_one_until = start + len(batch_slice)
                    retried = False
                    continue
                except Exception as e:
                    if _lost_write_conflict(e):
                        if len(batch_slice) > 1:
                            size = await self._halve_after_conflict(len(batch_slice))
                            continue
                        # Nothing left to halve: this record alone waits longer each time, and the slices before it
                        # are not written again.
                        if lost_alone == CONFLICT_RETRIES:
                            mark_conflict_retries_spent(e)
                            raise
                        self.logger.warning(
                            "Write conflict writing one record (attempt %d/%d); writing it again",
                            lost_alone + 1, CONFLICT_RETRIES + 1,
                        )
                        await wait_out_conflict(lost_alone)
                        lost_alone += 1
                        continue
                    # The server rolled the slice back whole; the slices before it stay committed.
                    if not is_timeout(self, e, explicit=_SLICE_EXPLICIT) or not take_timeout_retry():
                        raise
                    if slice_size == size:
                        size = (len(batch_slice) + 1) // 2
                    self.logger.warning(
                        "Graph transaction timed out writing %d records; writing them again %d at a time",
                        len(batch_slice), (len(batch_slice) + 1) // 2,
                    )
                    await wait_out_timeout()
                    retried = True
                    continue
                start += len(batch_slice)
                retried = False
                lost_alone = 0
                # Before the next slice starts: a re-run finds this slice's records
                # unchanged and would redo none of it. A slice that rolled back
                # does not get here.
                *written_slice, published, link_work = written
                saved.extend(written_slice[0])
                await self._after_slice_committed(*written_slice, published=published, link_work=link_work)
            return answer()
        except Exception as e:
            if not will_retry(self, e):
                # A retry re-runs the whole call, so after a partial commit this also counts
                # records an earlier attempt stored (docs/logging.md, "Connector sync runs").
                _stats_sink().records[RecordOutcome.FAILED] += (
                    -len(quarantined) if sent_again_if_failed else len(records_with_permissions) - settled
                )
            self._log_failure(f"Transaction on_new_records failed: {str(e)}", e)
            raise e


    @retry_on_deadlock()
    async def on_record_content_update(
        self,
        record: Record,
        permissions: list[Permission] | None = None,
        *,
        content_changed: bool = True,
    ) -> None:
        moved_virtual_record_ids: list[tuple[str, str | None]] = []
        narrowed_connectors: set[str] = set()
        pending_moves: list[PendingMove] = []
        should_publish = False
        processed_record: Record | None = None
        title_changes: dict[str, Record] = {}
        # A content update that brings no grants must keep the stored ones: a
        # record flagged ``rewrite_permissions`` would otherwise be rewritten
        # with nothing and lose all access. Only an explicit list (even []) replaces.
        replace = permissions is not None and bool(record.rewrite_permissions)
        await self.limit_if_licence_lapsed([record.connector_id])
        async with self._drop_access_after(narrowed_connectors), self._sync_transaction(explicit=True) as tx_store:
            processed_record, pending_moves = await self._process_record(
                record,
                list(permissions) if replace else [],
                tx_store,
                moved_virtual_record_ids,
                narrowed_connectors=narrowed_connectors,
                replace_permissions=replace,
                content_changed=content_changed,
                title_changes=title_changes,
            )

            if processed_record is not None and processed_record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value:
                self.logger.debug(
                    f"Skipping content update event for record {record.id} with AUTO_INDEX_OFF status"
                )
            elif processed_record is not None:
                # A caller that says the content did not change (a write only to keep the stored grants) gets the
                # event only when the save asked for indexing, as on_new_records does; a kept outcome would only
                # repeat work. Callers that do not say keep publishing: calling this is itself the statement that
                # the content changed, which the two rows may not show (the same revision, no checksum).
                should_publish = content_changed or _requests_index_event(processed_record)
            # moved files first (see _write_records_slice)
            published = should_publish and not pending_moves and await self._publish_with_commit(
                tx_store, [(record.id, self._record_event(processed_record, "updateRecord"))], _record_events_topic(1))

        await self._publish_record_titles(title_changes.values())
        await self._publish_membership_sync(moved_virtual_record_ids)
        await self._flush_pending_blob_moves(pending_moves)

        if should_publish:
            if not published:
                await self.messaging_producer.send_message(
                    _record_events_topic(1), self._record_event(processed_record, "updateRecord"), key=record.id,
                )
            await self._mark_queued_after_publish([record.id])

    # No @retry_on_deadlock: the push owns its retry loop (bounded in attempts and time), so a
    # lost transaction is not retried inside each of the service's attempts.
    async def on_pushed_record(
        self,
        record: Record,
        *,
        expected: PushExpect | None,
        new: PushSet,
        content_changed: bool,
    ) -> PushOutcome:
        """Write a record a caller pushed, claimed against a concurrent push or trash.

        The first statement of the (explicit) transaction is the conditional claim; the record
        is then upserted in the same transaction. A claim that does not apply, or a record the
        upsert skips (one in the trash), raises and rolls everything back, so nothing is half
        written and the caller re-decides from what is stored. After the commit a content change
        publishes ``newRecord`` (a create) or ``updateRecord``; a failed publish leaves the
        record NOT_STARTED with a fresh ``queuedAt`` for the stranded-record sweep. Where the
        event can go into the transaction (``_publish_with_commit``) it commits with the write.
        """
        moved_virtual_record_ids: list[tuple[str, str | None]] = []
        narrowed_connectors: set[str] = set()
        title_changes: dict[str, Record] = {}
        await self.limit_if_licence_lapsed([record.connector_id])
        async with self._drop_access_after(narrowed_connectors), self._sync_transaction(explicit=True) as tx_store:
            if getattr(tx_store, "explicit", False) is not True:
                # Without one transaction the claim commits alone, and two creates of a key can both win it.
                raise RuntimeError(
                    "A pushed record needs a real graph transaction; enable explicit transactions "
                    "(NEO4J_EXPLICIT_TRANSACTIONS or NEO4J_CREATE_TRANSACTIONS)."
                )
            claim = await tx_store.claim_push_record(
                kb_id=record.connector_id, org_id=record.org_id, key=record.id, expected=expected, new=new,
            )
            if claim is not PushClaim.CLAIMED:
                raise PushClaimRefused(claim)
            existing = None if expected is None else await tx_store.get_record_by_key(record.id)
            processed, pending_moves = await self._process_record(
                record, [], tx_store, moved_virtual_record_ids,
                publishes_event=content_changed, narrowed_connectors=narrowed_connectors,
                title_changes=title_changes,
            )
            if processed is None:
                raise PushRecordSkipped(record.id)
            if content_changed and processed.indexing_status != ProgressStatus.NOT_STARTED.value:
                # An identical re-push that stores a new document keeps the stored revision, so the
                # upload branch of _process_record carried the stored status (FAILED) over and stamped nothing.
                processed.indexing_status = ProgressStatus.NOT_STARTED.value
                self._stamp_queued_at(processed, Record.from_arango_base_record(existing) if existing is not None else None)
                await tx_store.batch_upsert_records([processed])
            elif expected is not None and not content_changed and existing is not None:
                # A rename or version bump: indexing owns its state, which the upsert must not reset.
                self._preserve_indexing_state(processed, Record.from_arango_base_record(existing))
                await tx_store.batch_upsert_records([processed])
            # A push opened before the delete's marker read the KB as live in its snapshot (Arango).
            # Read it again outside the transaction, so a marker committed since is seen. A store whose
            # transactions see it reads it in this one: a second connection per push can use up the pool.
            sees_marker = getattr(self.data_store_provider.graph_provider, "transaction_sees_later_commits", False) is True
            await self._refuse_if_kb_not_live(record.connector_id, **({"transaction": tx_store.txn} if sees_marker else {}))
            event = "newRecord" if expected is None else "updateRecord"
            # moved files first (see _write_records_slice)
            published = content_changed and not pending_moves and await self._publish_with_commit(
                tx_store, [(record.id, self._record_event(processed, event))])
        await self._publish_record_titles(title_changes.values())
        await self._publish_membership_sync(moved_virtual_record_ids)
        await self._flush_pending_blob_moves(pending_moves)
        if not content_changed:
            return PushOutcome(event=None, published=False)
        try:
            if not published and await self.messaging_producer.send_message(
                "record-events", self._record_event(processed, event), key=record.id,
            ) is False:
                raise RuntimeError("the message broker did not accept the event")
        except Exception as e:
            self.logger.error("Push of record %s committed but %s was not published: %s", record.id, event, e)
            return PushOutcome(event=event, published=False)
        await self._mark_queued_after_publish([record.id])
        return PushOutcome(event=event, published=True)

    @contextlib.asynccontextmanager
    async def write_transaction(self) -> AsyncIterator[TransactionStore]:
        """One real graph transaction, noted like any sync write, for a writer that
        makes its own graph writes. The caller drops cached access."""
        async with self._sync_transaction(explicit=True) as tx_store:
            if getattr(tx_store, "explicit", False) is not True:
                raise RuntimeError(
                    "This write needs a real graph transaction; enable explicit transactions "
                    "(NEO4J_EXPLICIT_TRANSACTIONS or NEO4J_CREATE_TRANSACTIONS)."
                )
            yield tx_store

    async def publish_record_events(self, events: list[tuple[Record, str]]) -> list[str]:
        """Publish ``(record, eventType)`` after their write has committed. Returns the
        ids that were not published; the stranded-record sweep sends those again."""
        messages: list[tuple[str, dict[str, Any]]] = []
        failed: list[str] = []
        for record, event_type in events:
            try:
                messages.append((record.id, self._record_event(record, event_type)))
            except Exception as e:
                self.logger.error("Record %s committed but %s was not published: %s", record.id, event_type, e)
                failed.append(record.id)
        published: list[str] = []
        if messages:
            # In one call: a producer that paces an organization then waits once, not once for each record.
            try:
                taken = await self.messaging_producer.send_messages("record-events", messages)
            except Exception as e:
                self.logger.error("Events of committed records were not published: %s", e)
                taken = []
            for (record_id, _), ok in itertools.zip_longest(messages, taken, fillvalue=False):
                (published if ok else failed).append(record_id)
        if failed:
            self.logger.error("%d of %d records committed but were not published: %s", len(failed), len(events), ", ".join(failed))
        if published:
            await self._mark_queued_after_publish(published)
        return failed

    async def _refuse_if_kb_not_live(self, kb_id: str, *, transaction: str | None = None) -> None:
        """Raise ``PushClaimRefused`` when the KB is gone or being deleted. A failed read raises as is."""
        graph = self.data_store_provider.graph_provider
        scope = {"transaction": transaction} if transaction else {}
        kb = await graph.get_document(kb_id, CollectionNames.APPS.value, raise_on_error=True, **scope)
        if kb is None:
            raise PushClaimRefused(PushClaim.KB_MISSING)
        if kb.get("status") == KB_DELETING_STATUS:
            raise PushClaimRefused(PushClaim.KB_DELETING)

    @staticmethod
    def _code_path_changed(new_record: Record, old_record: Record) -> bool:
        """A code file's path is in what was embedded -- its block headers and
        summary name it -- so a rename re-indexes it even when the bytes are the same (P-8)."""
        return (
            getattr(new_record.record_type, "value", new_record.record_type) == RecordType.CODE_FILE.value
            and getattr(new_record, "file_path", None) != getattr(old_record, "file_path", None)
        )

    @staticmethod
    def _keep_the_stored_text_mime(new_record: Record, old_record: Record) -> None:
        """The mime to save for a file already stored (file_types.mime_to_store).

        A .log/.cfg stored as text/plain keeps it and the text reader it had; one stored
        under its own mime keeps that when its connector sends text/plain again.
        """
        new_record.mime_type = file_types.mime_to_store(
            getattr(new_record, "mime_type", None),
            getattr(new_record, "record_name", None),
            getattr(old_record, "mime_type", None),
            existing=True,
        )

    @staticmethod
    def _file_type_changed(new_record: Record, old_record: Record) -> bool:
        """A rename to another file type (.txt to .md) needs a new parse of the same bytes."""
        if (
            new_record.mime_type != MimeTypes.UNKNOWN.value
            and new_record.mime_type != old_record.mime_type
        ):
            return True
        if not (isinstance(new_record, FileRecord) and new_record.is_file):
            return False
        return (
            PurePosixPath(new_record.record_name).suffix.lower()
            != PurePosixPath(old_record.record_name).suffix.lower()
        )

    def _note_sync_progress(
        self,
        record: Record,
        existing_record: Record | None,
        *,
        restored_from_trash: bool,
        content_changed: bool,
    ) -> None:
        """Count the record into the running sync of its connector, if one is running here."""
        progress = current_sync_progress(record.connector_id)
        if progress is None:
            return
        # What the stats leave out, the run counts leave out too: placeholders,
        # internal records and folders hold nothing anyone searches for.
        if record.is_placeholder or record.is_internal or getattr(record, "is_file", True) is False:
            progress.touch()
            return
        # A placeholder is a stand-in (a page known only from a link to it): the record that replaces it is new.
        if existing_record is None or existing_record.is_placeholder or restored_from_trash:
            kind = ChangeKind.NEW
        elif (
            content_changed
            or record.external_revision_id != existing_record.external_revision_id
            # Some sources (Google Drive) keep the revision when only the name changes.
            or record.record_name != existing_record.record_name
        ):
            kind = ChangeKind.CHANGED
        else:
            kind = ChangeKind.UNCHANGED
        pending = _PENDING_PROGRESS_NOTES.get()
        if pending is None:
            progress.note_record(record.id, kind)
        else:
            progress.touch()
            pending.append((progress, record.id, kind))

    async def _keep_stored_content(self, record: Record, tx_store: TransactionStore) -> None:
        """For a save that is followed by the one carrying the content, or that is not about content at all: what
        says which content is stored stays. A connector compares these with its source, so writing the new ones here
        would hide the change from the next sync if this one stopped before the content was saved."""
        stored = await tx_store.get_record_by_external_id(
            connector_id=record.connector_id, external_id=record.external_record_id,
        )
        # A stored placeholder is held too: its revision stays empty, so the content is still seen as new.
        if stored is None or record.is_placeholder:
            return
        for name in ("external_revision_id", "md5_hash", "version", "source_updated_at", *_VERSION_FIELDS):
            record.take_from_stored(name, getattr(stored, name))
        if stored.size_in_bytes is not None:
            record.take_from_stored("size_in_bytes", stored.size_in_bytes)
        if isinstance(record, FileRecord):
            held = await tx_store.get_file_record_by_id(stored.id)
            # With no file row there is nothing to compare with the source, and none may appear yet: a mark written
            # now would make the next sync find the content it never saved unchanged.
            for name in ("quick_xor_hash", "crc32_hash", "sha1_hash", "sha256_hash", "ctag", "etag"):
                record.take_from_stored(name, getattr(held, name, None))

    def _preserve_indexing_state(self, record: Record, existing_record: Record) -> None:
        """Carry the stored indexing lifecycle onto a metadata-only write.

        These fields belong to the indexing pipeline, not to a metadata refresh.
        The caller supplies a record it hydrated for its own purpose — GitLab's
        commit-timestamp backfill reads every record up front and writes them back
        minutes later — so whatever it carries is a stale snapshot, and
        to_arango_base_record rewrites the whole document. On top of that,
        _process_record resets a COMPLETED record to NOT_STARTED to request a
        re-index, but this path publishes no event and nothing consumes
        NOT_STARTED, which strands the record permanently.
        """
        # A stub is never indexed, so the AUTO_INDEX_OFF _process_record gave it
        # wins over a stale stored status (such as an old QUEUED).
        # Taken for this save only: a later save of the same object starts from what its caller set, so a content
        # save is not held to an old outcome (or to AUTO_INDEX_OFF after the filter was switched on).
        if not record.is_placeholder:
            record.take_from_stored("indexing_status", existing_record.indexing_status)
        for name in (
            "parsing_status", "extraction_status", "processing_started_at", "reason", "is_vlm_ocr_processed",
        ):
            record.take_from_stored(name, getattr(existing_record, name))
        # The checksum and the revision name the content the state kept above is about. A new checksum under a new
        # revision is content nothing has indexed: only a content save, which resets the state, may write it. A
        # source that sends no checksum still moves its revision here and keeps the stored checksum.
        if (
            record.md5_hash and record.md5_hash != existing_record.md5_hash
            and record.external_revision_id != existing_record.external_revision_id
            and not record.is_placeholder and not existing_record.is_placeholder
        ):
            for name in ("external_revision_id", "md5_hash", "version", *_VERSION_FIELDS):
                record.take_from_stored(name, getattr(existing_record, name))
            if existing_record.size_in_bytes is not None:
                record.take_from_stored("size_in_bytes", existing_record.size_in_bytes)
        elif not record.md5_hash and existing_record.md5_hash:
            record.take_from_stored("md5_hash", existing_record.md5_hash)
        # A connector may report these from the source: keep its value when it has one.
        # size_in_bytes=0 is valid (empty file) — only fall back when unset.
        if record.size_in_bytes is None and existing_record.size_in_bytes is not None:
            record.take_from_stored("size_in_bytes", existing_record.size_in_bytes)
        if not record.storage_document_id and existing_record.storage_document_id:
            record.take_from_stored("storage_document_id", existing_record.storage_document_id)

    @retry_on_deadlock()
    async def on_record_metadata_update(
        self, record: Record, *, existing_only: bool = False, content_follows: bool = False,
    ) -> None:
        """Persist source-metadata changes (timestamps, name, url) for an existing record.

        Leaves the indexing lifecycle untouched — see ``_preserve_indexing_state``.

        ``existing_only``: for a caller refreshing a record it read earlier, without
        new content. Nothing is written when the record is no longer stored (purged
        since), instead of adding it with no indexing event, and the checksum and size
        stay as stored now, as indexing may have written them since that read.

        ``content_follows``: the content changed too and ``on_record_content_update`` is called next; it alone
        stores the new content's revision and checksums.
        """
        moved_virtual_record_ids: list[tuple[str, str | None]] = []
        narrowed_connectors: set[str] = set()
        pending_moves: list[PendingMove] = []
        title_changes: dict[str, Record] = {}
        await self.limit_if_licence_lapsed([record.connector_id])
        async with self._drop_access_after(narrowed_connectors), self._sync_transaction(explicit=True) as tx_store:
            # Locked first: the indexing state read here is written back below.
            await tx_store.lock_stored_records([record], self.org_id or record.org_id)
            existing_record = await tx_store.get_record_by_external_id(connector_id=record.connector_id,
                                                                   external_id=record.external_record_id)
            if existing_only:
                if existing_record is None:
                    return
                record.take_from_stored("md5_hash", existing_record.md5_hash)
                record.take_from_stored("size_in_bytes", existing_record.size_in_bytes)
            if content_follows:
                await self._keep_stored_content(record, tx_store)
            processed_record, process_moves = await self._process_record(
                record, [], tx_store, moved_virtual_record_ids, publishes_event=False,
                narrowed_connectors=narrowed_connectors, title_changes=title_changes,
            )
            pending_moves.extend(process_moves)
            if processed_record and existing_record is not None:
                self._preserve_indexing_state(processed_record, existing_record)
                await tx_store.batch_upsert_records([processed_record])

        await self._flush_pending_blob_moves(pending_moves)
        await self._publish_record_titles(title_changes.values())

        # This path deliberately publishes no indexing event and preserves the
        # indexing lifecycle, so nothing downstream would ever recompute
        # membership for a record that changed groups here.
        await self._publish_membership_sync(moved_virtual_record_ids)

    async def _halve_after_conflict(self, count: int) -> int:
        """The records to write per transaction from here on, after one of ``count`` lost an ArangoDB write conflict.

        ArangoDB refuses a transaction that writes a document another writer changed after it began. Over records that
        indexing is working through, a large batch meets such a change on every attempt, however long it waits between
        them; a smaller one is open for less time over fewer documents. Neo4j and PostgreSQL make a writer wait for the
        row instead, and never get here."""
        size = (count + 1) // 2
        self.logger.warning("Write conflict writing %d records; writing them again %d at a time", count, size)
        await wait_out_conflict()
        return size

    # Not @retry_on_deadlock: a move already committed must not be applied again (its old id may by then name the record
    # a later move put there), so each slice is retried on its own, in _move_records.
    async def on_records_moved(
        self,
        moves: list[tuple[str, Record, list[Permission]]],
        *,
        permissions_fetched: bool = False,
        check: Callable[[TransactionStore], Awaitable[None]] | None = None,
    ) -> None:
        """Apply in-place rename / move for a batch of records.

        ``check`` runs first in the transaction that writes the moves; what it
        raises is raised here and nothing is written.

        ``permissions_fetched``: each move's permission list is the complete one
        the connector read for the record (Local FS). Only then may a full sync
        replace the record's grants with it; otherwise they are added to, as the
        GitHub and GitLab connectors pass none for a rename.

        Each element of *moves* is ``(old_external_id, new_record, permissions)``
        where *old_external_id* is the ``external_record_id`` that was previously
        stored for this record and *new_record* carries the updated path, name,
        weburl and external_revision_id.

        For each move the existing DB vertex is reused (same ``id``), avoiding a
        delete-and-recreate cycle.  The parent-child edge is re-pointed to the new
        parent.          A ``updateRecord`` event (triggering re-indexing) is emitted only when
        the blob SHA changed. A move without content change still publishes
        ``syncVectorMembership`` so vector ``recordGroupIds`` stay current.

        Falls back to a plain ``_process_record`` add when the old record is not
        found in the DB (e.g. dotfile that was never stored, or first sync after a
        force-push that cleared history).
        """
        # With a check the moves are written together or not at all.
        apart = _moves_that_can_commit_alone(moves) if check is None else 0
        size = len(moves)
        start = 0
        while start < len(moves):
            # Smaller slices end as one would: each move looks its records up after the moves before it. Past ``apart`` the
            # rest is one slice, so that no commit leaves moves behind that a connector could not send again.
            end = start + size if size == len(moves) else min(start + size, apart) if start < apart else len(moves)
            batch = moves[start:end]
            if await self._move_records(
                batch, permissions_fetched=permissions_fetched, check=check, divisible=start < apart and len(batch) > 1,
            ):
                start += len(batch)
            else:
                size = await self._halve_after_conflict(len(batch))

    @retry_on_deadlock()
    async def _move_records(
        self,
        moves: list[tuple[str, Record, list[Permission]]],
        *,
        permissions_fetched: bool,
        check: Callable[[TransactionStore], Awaitable[None]] | None,
        divisible: bool,
    ) -> bool:
        """One slice of ``on_records_moved``: its transaction, then the blobs and events it owes. False, with nothing
        written, when a ``divisible`` slice lost an ArangoDB write conflict: the caller writes it again in smaller ones."""
        moves_written = False
        records_to_reindex: list[Record] = []
        new_records_to_publish: list[Record] = []
        membership_vrids: list[tuple[str, str | None]] = []
        duplicate_delete_payloads: list[dict] = []
        fallback_pending_moves: list[PendingMove] = []
        moved_with_old_path: list[tuple[Record, Record, str | None]] = []
        title_changes: dict[str, Record] = {}
        narrowed_connectors: set[str] = set()

        def _is_publishable(record: Record) -> bool:
            return (
                record.indexing_status != ProgressStatus.AUTO_INDEX_OFF.value
                and not record.is_internal
            )

        try:
            await self.limit_if_licence_lapsed(record.connector_id for _, record, _ in moves)
            # Explicit, so the locks a check takes hold until the moves are committed.
            async with self._drop_access_after(narrowed_connectors), self._sync_transaction(explicit=True) as tx_store:
                if check is not None:
                    await check(tx_store)
                # One lock for the batch, before the stored records are read.
                await tx_store.lock_stored_records(
                    [record for _, record, _ in moves], self.org_id or moves[0][1].org_id,
                    also=[(record.connector_id, old_external_id) for old_external_id, record, _ in moves],
                )
                # Snapshot old paths BEFORE any mutations in the loop.
                # Sequential: an ArangoDB stream transaction does not support
                # overlapping requests on the same transaction id.
                old_path_snap: dict[str, str | None] = {}
                storage_cleanup = self._get_storage_cleanup()
                if storage_cleanup:
                    for old_ext_id, new_rec, _ in moves:
                        old_rec = await tx_store.get_record_by_external_id(
                            connector_id=new_rec.connector_id,
                            external_id=old_ext_id,
                        )
                        if not old_rec:
                            continue
                        try:
                            old_path_snap[old_ext_id] = await storage_cleanup.build_record_path(
                                old_rec, transaction=tx_store.txn,
                            )
                        except Exception as e:
                            if self._must_propagate(e, tx_store):
                                raise
                            self.logger.warning(
                                "Snapshot: failed for record %s: %s",
                                old_rec.id, str(e),
                            )

                for old_external_id, new_record, permissions in moves:
                    new_record.org_id = self.org_id or new_record.org_id

                    old_record = await tx_store.get_record_by_external_id(
                        connector_id=new_record.connector_id,
                        external_id=old_external_id,
                    )

                    if _owned_elsewhere(old_record, self.org_id):
                        self.logger.error(
                            "Skipping move of %s: record %s belongs to another org", old_external_id, old_record.id
                        )
                        continue

                    if old_record is not None and not is_live_record(old_record):
                        # A move of a record in the trash leaves it where it is.
                        self.logger.debug(
                            "Skipping move of %s: record %s is in the trash", old_external_id, old_record.id
                        )
                        continue

                    if old_record is None:
                        processed, process_moves = await self._process_record(
                            new_record, permissions, tx_store, permissions_fetched=permissions_fetched,
                            title_changes=title_changes,
                        )
                        fallback_pending_moves.extend(process_moves)
                        if processed:
                            new_records_to_publish.append(processed)
                        continue

                    # A CREATED for the new path can be applied before this move
                    # (the desktop reports both, and one page concatenates several
                    # journal batches), minting a second vertex at the id we are
                    # about to write. Records upsert by vertex id, not external id,
                    # so both would survive and every lookup would resolve to an
                    # arbitrary one of the pair.
                    # A holder in the trash is never retired: that would destroy the
                    # trash entry and publish deleteRecord for its content. It gives
                    # the id up in the upsert below instead.
                    duplicate = await tx_store.get_record_by_external_id(
                        connector_id=new_record.connector_id,
                        external_id=new_record.external_record_id,
                        visibility=RecordVisibility.LIVE,
                    )
                    if duplicate is not None and duplicate.id != old_record.id and _owned_elsewhere(
                        duplicate, self.org_id
                    ):
                        self.logger.error(
                            "Skipping move of %s: the record holding its new external id (%s) belongs to another org",
                            old_external_id, duplicate.id,
                        )
                        continue
                    if duplicate is not None and duplicate.id != old_record.id:
                        self.logger.warning(
                            "Retiring duplicate record %s: external id %s is already "
                            "held by the record being moved (%s)",
                            duplicate.id,
                            new_record.external_record_id,
                            old_record.id,
                        )
                        # Capture the cleanup payload before the vertex is gone —
                        # once deleted it can no longer be looked up by id, and an
                        # indexed duplicate would otherwise leave an orphaned,
                        # unreachable vector behind (see _publish_delete_events).
                        duplicate_vrid = getattr(duplicate, "virtual_record_id", None)
                        if isinstance(duplicate_vrid, str) and duplicate_vrid:
                            duplicate_delete_payloads.append({
                                "orgId": getattr(duplicate, "org_id", self.org_id),
                                "recordId": duplicate.id,
                                "version": getattr(duplicate, "version", 1),
                                "virtualRecordId": duplicate_vrid,
                                "connectorId": getattr(duplicate, "connector_id", None),
                            })

                        # The duplicate can have picked up real children within this
                        # same batch (e.g. an ancestor placeholder minted for a
                        # not-yet-moved folder, which files landing in it then
                        # parented themselves under). delete_record_by_key issues a
                        # DETACH DELETE, so those PARENT_CHILD edges must be
                        # re-pointed at the surviving vertex (old_record.id, about
                        # to become new_record.id) before the duplicate is gone, or
                        # the children are silently orphaned from the tree.
                        # Strict: read as empty, a failure would delete the duplicate with its children's edges.
                        duplicate_children = await tx_store.get_edges_from_node(
                            f"{CollectionNames.RECORDS.value}/{duplicate.id}",
                            CollectionNames.NODE_RELATIONS.value,
                            raise_on_error=True,
                        )
                        # Those children reach the user through the duplicate too:
                        # search walks INHERIT_PERMISSIONS up to the group, so a
                        # child left pointing at a deleted vertex is found by nobody.
                        # Both reads come before any write: a failed one raises before
                        # anything changes, so the children keep the edges they had and
                        # none are left on a record whose move did not happen.
                        inheriting = await tx_store.get_edges_to_node(
                            f"{CollectionNames.RECORDS.value}/{duplicate.id}",
                            CollectionNames.INHERIT_PERMISSIONS.value,
                            raise_on_error=True,
                        )
                        for edge in duplicate_children:
                            if edge.get("relationshipType") != RecordRelations.PARENT_CHILD.value:
                                continue
                            child_id = str(edge.get("_to", "")).split("/")[-1]
                            if child_id:
                                await tx_store.create_record_relation(
                                    old_record.id, child_id, RecordRelations.PARENT_CHILD.value
                                )
                        for edge in inheriting:
                            child_id = _edge_source_record_id(edge)
                            if child_id and child_id != old_record.id and not await self._unlicensed(new_record.connector_id, tx_store=tx_store):
                                await tx_store.create_inherit_permissions_relation_record(
                                    child_id, old_record.id
                                )

                        # One write: the delete takes the duplicate's own parent edge
                        # with it, where a separate edge delete could commit alone.
                        await tx_store.delete_record_by_key(duplicate.id)

                    old_path = old_path_snap.get(old_external_id)
                    moved_with_old_path.append((new_record, old_record, old_path))

                    content_changed = (
                        new_record.external_revision_id != old_record.external_revision_id
                    )
                    self._keep_the_stored_text_mime(new_record, old_record)
                    needs_reindex = self._content_changed(
                        new_record, old_record
                    ) or self._code_path_changed(new_record, old_record)

                    is_kb_item = new_record.origin == OriginTypes.UPLOAD
                    if not is_kb_item:
                        # Drop the stale parent-child edge so _handle_parent_record can
                        # create the correct one pointing at the new parent folder. A KB
                        # item re-points it in the single move write below.
                        await tx_store.delete_parent_child_edge_to_record(old_record.id)
                    # And the inheritance edge that came with it, which the new parent's
                    # edge does not replace: left behind, the old parent's readers would
                    # keep reaching the record.
                    if _leaves_its_parent(new_record, old_record):
                        narrowed_connectors.add(new_record.connector_id)
                    if old_record.parent_external_record_id:
                        previous_parent = await tx_store.get_record_by_external_id(
                            connector_id=new_record.connector_id,
                            external_id=old_record.parent_external_record_id,
                        )
                        if previous_parent:
                            await tx_store.delete_inherit_permissions_relation_record(
                                old_record.id, previous_parent.id
                            )

                    # Reuse the existing DB vertex id so all downstream edges
                    # (permissions, belongs-to, etc.) survive the path change.
                    new_record.id = old_record.id

                    # Keep stored Git/source timestamps when the connector did not
                    # supply real ones (e.g. rename path with null timestamps).
                    if new_record.source_created_at is None:
                        new_record.source_created_at = old_record.source_created_at
                    if new_record.source_updated_at is None:
                        new_record.source_updated_at = old_record.source_updated_at
                    carry_version_time(new_record, old_record)

                    # Same contract as _process_record: connectors that leave version
                    # at 0 (GitLab) inherit / bump on content change; placeholders are
                    # not content versions (stub refresh keeps stored; stub→real = 0).
                    if new_record.version == 0:
                        if new_record.is_placeholder:
                            new_record.take_from_stored("version", old_record.version)
                        elif not old_record.is_placeholder:
                            new_record.take_from_stored(
                                "version", old_record.version + (1 if content_changed else 0),
                            )

                    self._carry_insert_only_fields(new_record, old_record)
                    if not needs_reindex:
                        # The move rewrites the whole vertex, and nothing is
                        # re-parsed, so the checksum and parse/extraction state
                        # must come from the stored record.
                        self._preserve_indexing_state(new_record, old_record)
                    record_group_id = (
                        None
                        if new_record.origin == OriginTypes.UPLOAD
                        else await self._handle_record_group(new_record, tx_store)
                    )
                    if self._title_event_due(new_record, old_record):
                        title_changes[new_record.id] = new_record

                    if needs_reindex:
                        if new_record.indexing_status != ProgressStatus.AUTO_INDEX_OFF.value:
                            new_record.indexing_status = ProgressStatus.QUEUED.value
                        self._stamp_queued_at(new_record, old_record)
                        records_to_reindex.append(new_record)
                        if not _is_publishable(new_record):
                            # Content changed *and* the group moved, but the
                            # reindex publish is filtered out below — so nothing
                            # would ever recompute this record's membership and
                            # its chunks would keep pointing at the old group.
                            # Carrying the VRID also keeps the reused vertex from
                            # being upserted with a null one, which would orphan
                            # those chunks outright.
                            vrid = (
                                new_record.virtual_record_id
                                or old_record.virtual_record_id
                            )
                            if isinstance(vrid, str) and vrid:
                                if not new_record.virtual_record_id:
                                    new_record.virtual_record_id = vrid
                                membership_vrids.append(
                                    (vrid, new_record.connector_id)
                                )
                    else:
                        # Carry the VRID across explicitly: the upsert below reuses
                        # the existing vertex, so leaving this unset would null
                        # virtualRecordId and orphan every vector point keyed by it.
                        vrid = new_record.virtual_record_id or old_record.virtual_record_id
                        if isinstance(vrid, str) and vrid:
                            if not new_record.virtual_record_id:
                                new_record.virtual_record_id = vrid
                            membership_vrids.append(
                                (vrid, new_record.connector_id)
                            )

                    if is_kb_item:
                        # belongsTo / inheritPermissions already exist on the reused vertex,
                        # so the idempotent re-link is a no-op unless they were missing.
                        await self._link_kb_record_to_app(new_record, tx_store)
                        await self._handle_record_permissions(new_record, permissions, tx_store)
                        # The move itself is the last write and a single one: the record
                        # (its externalParentId) and its PARENT_CHILD edge, re-pointed by
                        # _key, or removed for the KB root. On Neo4j each statement commits
                        # on its own, so written apart a failure left the item in no folder,
                        # or in its old one under a path that no longer matched.
                        await tx_store.upsert_record_under_parent(
                            new_record, new_record.parent_external_record_id or None
                        )
                        _collect_record_change(new_record, RecordOutcome.UPDATED if needs_reindex else None)
                    else:
                        # The release shares this write: on Neo4j each statement commits on
                        # its own, so a release written first outlived a refused move.
                        prepare_record_links(new_record, old_record, reads_links=False)
                        await tx_store.batch_upsert_records([new_record], release_trashed_external_ids=True)
                        _collect_record_change(new_record, RecordOutcome.UPDATED if needs_reindex else None)

                        # existing_record=None forces _handle_parent_record to build a
                        # fresh parent edge (the stale one was deleted above). It runs
                        # before the group link, which needs to know where the parent is.
                        placement = await self._handle_parent_record(
                            new_record, tx_store, existing_record=None
                        )
                        if record_group_id or self._leaves_for_unstored_group(
                            new_record, record_group_id, old_record
                        ):
                            await self._link_record_to_group(
                                new_record, record_group_id, tx_store, old_record, narrowed_connectors,
                                parent_in_other_group=placement.permissions_from_group,
                                parent_outside_group=placement.parent_outside_group,
                            )

                        await self._handle_record_people(new_record, tx_store)

                        # As in _process_record: only a complete, fetched list
                        # replaces the grants, and only on the record's first
                        # such write in a full sync.
                        whole_list = permissions_fetched and not new_record.adds_permissions
                        replace_permissions = whole_list and self._first_full_sync_visit(
                            new_record.connector_id, PERMISSIONS_REWRITTEN, new_record.id
                        )
                        await self._handle_record_permissions(
                            new_record, permissions, tx_store, replace=replace_permissions
                        )
                        if whole_list:
                            self._note_full_sync_seen(new_record.connector_id, PERMISSIONS_REWRITTEN, new_record.id)
                        self._note_record_access(new_record, listed=permissions_fetched)
                        self._note_full_sync_seen(
                            new_record.connector_id, CollectionNames.RECORDS.value, new_record.id
                        )
                        self._note_full_sync_seen(
                            new_record.connector_id, CollectionNames.RECORD_GROUPS.value, record_group_id
                        )
                        # A new path or name is a change, whether or not the content moved with it.
                        self._note_sync_progress(
                            new_record, old_record, restored_from_trash=False, content_changed=True
                        )

                # The connector's structure counter, which closing the transaction would write: losing it is a conflict of
                # this slice too, and must be met while the slice can still be told apart from what follows it.
                await tx_store.flush_scope_generation()
                # Past the moves' own writes a failure may leave them stored (the link work runs after the commit), so
                # from here a conflict runs the slice again whole, as retry_on_deadlock does.
                moves_written = True

            # Compute and attempt the storage move for every record that was
            # actually moved (not new) BEFORE publishing any Kafka event below
            # -- a downstream consumer reindexing off updateRecord must never
            # see graph=new location while storage/Mongo still says old
            # location.
            pending_moves: list[PendingMove] = []
            storage_cleanup = self._get_storage_cleanup()
            if storage_cleanup:
                for new_record, old_record, old_path in moved_with_old_path:
                    if old_path is None:
                        continue
                    name_changed = new_record.record_name != old_record.record_name
                    parent_changed = (
                        getattr(new_record, "parent_external_record_id", None)
                        != getattr(old_record, "parent_external_record_id", None)
                    )
                    # new_record.record_group_id was set to the NEW group by
                    # _handle_record_group earlier in this same loop iteration
                    # (above, before batch_upsert_records); old_record still
                    # carries the group it was fetched with. A record
                    # reassigned to a different group changes its
                    # records/<connector_id>/<group>/... prefix even with no
                    # name or parent change.
                    group_changed = (
                        getattr(new_record, "record_group_id", None)
                        != getattr(old_record, "record_group_id", None)
                    )
                    if not (name_changed or parent_changed or group_changed):
                        continue
                    try:
                        new_path = await storage_cleanup.build_record_path(new_record)
                    except Exception as e:
                        self.logger.warning(
                            "Failed to compute new path for record %s: %s", new_record.id, str(e)
                        )
                        continue
                    if new_path is None:
                        continue
                    pending_moves.append((
                        self.org_id, old_path, new_path,
                        await self._blob_move_owner(new_record, old_record, storage_cleanup),
                    ))

            # Attempt the storage move BEFORE publishing -- a downstream consumer
            # reindexing off updateRecord must never see graph=new location while
            # storage/Mongo still says old location.
            await self._flush_pending_blob_moves(pending_moves + fallback_pending_moves)
            await self._publish_record_titles(title_changes.values())

            # Publish events outside the transaction.
            def _publishable(candidates: list[Record]) -> list[Record]:
                return [r for r in candidates if _is_publishable(r)]

            new_batch = [r for r in new_records_to_publish if _requests_index_event(r)]
            if new_batch:
                # `acked` is used, not discarded (it was): the CAS below is what
                # turns NOT_STARTED into QUEUED, and only for records whose event
                # actually landed -- see on_new_records.
                acked = await self.messaging_producer.send_messages(
                    "record-events",
                    [
                        (
                            record.id,
                            {
                                "eventType": "newRecord",
                                "timestamp": get_epoch_timestamp_in_ms(),
                                "payload": self._record_event_payload(record),
                            },
                        )
                        for record in new_batch
                    ],
                )
                await self._mark_queued_after_publish(
                    [r.id for r, ok in zip(new_batch, acked) if ok]
                )

            reindex_batch = _publishable(records_to_reindex)
            for record in reindex_batch:
                self.logger.debug(
                    "Firing updateRecord event for moved record %s (id=%s): content changed",
                    record.record_name,
                    record.id,
                )
            if reindex_batch:
                await self.messaging_producer.send_messages(
                    "record-events",
                    [
                        (
                            record.id,
                            {
                                "eventType": "updateRecord",
                                "timestamp": get_epoch_timestamp_in_ms(),
                                "payload": self._record_event_payload(record),
                            },
                        )
                        for record in reindex_batch
                    ],
                )

            await self._publish_membership_sync(membership_vrids)

            if duplicate_delete_payloads:
                await self._publish_delete_events(
                    {"payloads": duplicate_delete_payloads}
                )
            return True

        except Exception as e:
            if divisible and not moves_written and _lost_write_conflict(e):
                return False
            self._log_failure(f"on_records_moved failed: {e}", e, exc_info=True)
            raise

    @retry_on_deadlock()
    async def restore_trashed_records(
        self,
        connector_id: str,
        batch_id: str | None,
        items: list[dict[str, Any]],
        *,
        restore_source: DeleteSource = DeleteSource.USER,
        require_live_parent: bool = False,
    ) -> list[str]:
        """Bring records back from the trash in one transaction; return their ids.

        Each item is ``{"id", "name", "trashedExternalRecordId", "set"}``. A
        record that gave its external id up to another record gets it back,
        unless a live record holds it now: then nothing is restored, since two
        live records on one id would each be returned at random to a sync.
        Every item must still be in the trash under *batch_id*, or nothing is
        restored either. With *require_live_parent*, so must be nothing an
        item hangs under, unless it is restored with it. The caller re-indexes
        what comes back.
        """
        ids = [item["id"] for item in items]
        if not ids:
            return []
        reclaim: dict[str, str] = {}
        for item in items:
            external_id = item.get("trashedExternalRecordId")
            if not external_id:
                continue
            if external_id in reclaim.values():
                raise _same_source_refusal(item["id"], external_id)
            reclaim[item["id"]] = external_id
        restores = [
            {
                "id": item["id"],
                "set": dict(item.get("set") or {}),
                **({"reclaimExternalRecordId": reclaim[item["id"]]} if item["id"] in reclaim else {}),
            }
            for item in items
        ]

        async with self._sync_transaction(explicit=True) as tx_store:
            # Taking an id back from another record in the trash happens in the same
            # write as the restore: on Neo4j each statement commits on its own, so a
            # release written first outlived a refused restore.
            restored = await tx_store.restore_records(
                restores, batch_id, connector_id=connector_id, require_live_parent=require_live_parent
            )
            if set(restored) != set(ids):
                # Raising rolls the whole batch back, so it is never half restored.
                raise await self._restore_refusal(tx_store, connector_id, items, reclaim, ids, restored)
        platform_events.emit("record.restored", source=DeleteSource(restore_source).value, count=len(restored))
        await notify_kb_records_changed(connector_id, getattr(self, "org_id", None) or None)
        # The trash dropped the title points; write them back (after the commit).
        await self._publish_record_titles((await self.get_typed_records_by_ids(restored)).values())
        return restored

    @staticmethod
    async def _restore_refusal(
        tx_store: TransactionStore,
        connector_id: str,
        items: list[dict[str, Any]],
        reclaim: dict[str, str],
        ids: list[str],
        restored: list[str],
    ) -> RestoreRefused:
        """Why a restore that wrote nothing was refused, for the person who asked."""
        for item in items:
            external_id = reclaim.get(item["id"])
            if not external_id:
                continue
            holder = await tx_store.get_record_by_external_id(
                connector_id=connector_id, external_id=external_id, visibility=RecordVisibility.LIVE
            )
            if holder is not None and holder.id != item["id"]:
                name = item.get("name") or "This item"
                return RestoreRefused(
                    409,
                    f"'{name}' can't be restored because '{holder.record_name}' has taken its place. "
                    "That usually means the same item was added again after this one was deleted. "
                    f"To restore this one, delete '{holder.record_name}' first, then try again.",
                    blockedRecordId=item["id"],
                    conflicting_record_id=holder.id,
                    conflicting_record_name=holder.record_name,
                )
            trashed = await tx_store.get_record_by_external_id(
                connector_id=connector_id, external_id=external_id, visibility=RecordVisibility.DELETED
            )
            if trashed is not None and trashed.id != item["id"] and trashed.id in ids:
                return _same_source_refusal(trashed.id, external_id)
        return RestoreRefused(
            409,
            "Some of these items changed while they were being restored, so nothing was restored. "
            "Refresh the page and try again.",
            missing=sorted(set(ids) - set(restored)),
        )

    @staticmethod
    def _delete_messages(event_data: dict | None) -> list[tuple[str, dict]]:
        """The deleteRecord events of a delete result, for ``_publish_with_commit`` (malformed payloads are left to
        ``_publish_delete_events``, which reports them)."""
        return [
            (p["recordId"], {"eventType": "deleteRecord", "timestamp": get_epoch_timestamp_in_ms(), "payload": p})
            for p in (event_data or {}).get("payloads", []) if isinstance(p, dict) and p.get("recordId")
        ]

    async def _publish_delete_events(self, event_data: dict | None, *, published: bool = False) -> list[str]:
        """Publish deleteRecord events (Qdrant vector cleanup) for a delete result; with ``published`` the
        transaction already carried them and only malformed payloads are reported.

        Called AFTER the DB transaction commits so the graph vertex is gone before
        the indexing consumer runs its cleanup — a guard there skips vector deletion
        while a graph record still references the virtualRecordId.

        The graph deletion has already committed by the time this runs, so a
        publish failure here cannot be undone by raising — that would only make
        the caller misreport an already-completed deletion as failed. Retry
        transient broker hiccups, then return the record ids whose cleanup event
        could not be published (embeddings orphaned until a reconciliation pass)
        instead of raising, so callers can report success accurately and surface
        what still needs cleanup.
        """
        if not event_data:
            return []

        unpublished_record_ids: list[str] = []
        for payload in event_data.get("payloads", []):
            record_id = payload.get("recordId") if isinstance(payload, dict) else None
            if not record_id:
                # A malformed payload must not turn an already-committed
                # deletion into an unhandled exception; count it as an
                # unpublished cleanup instead of crashing the whole batch.
                self.logger.error(f"Skipping malformed deleteRecord payload: {payload!r}")
                unpublished_record_ids.append(str(payload))
                continue
            if published:
                continue
            async def publish(payload: dict = payload, record_id: str = record_id) -> None:
                event = {
                    "eventType": "deleteRecord",
                    "timestamp": get_epoch_timestamp_in_ms(),
                    "payload": payload,
                }
                if await self.messaging_producer.send_message("record-events", event, key=record_id) is False:
                    raise RuntimeError("the message broker did not accept the event")

            try:
                await retry_async(
                    publish,
                    logger=self.logger,
                    description=f"publish deleteRecord event for record {record_id}",
                )
            except Exception as e:
                self.logger.error(
                    f"Giving up publishing deleteRecord event for record {record_id} "
                    f"after retries; embeddings for this record are orphaned until "
                    f"reconciliation: {e}",
                    exc_info=True,
                )
                unpublished_record_ids.append(record_id)
        return unpublished_record_ids

    @retry_on_deadlock()
    async def on_record_deleted(self, record_id: str) -> bool:
        """Delete one connector record; True when it is in the trash instead.

        On True a caller that also removes the record's stored file must keep
        it: the file belongs to the trash entry until the purge removes both.
        """
        if await is_soft_delete_enabled(self.config_service):
            async with self.data_store_provider.transaction() as tx_store:
                # A failed read must raise: None would read as "already gone"
                # and the caller does not deliver this delete again.
                existing = await tx_store.get_record_by_key(record_id, raise_on_error=True)
            if existing and _owned_elsewhere(existing, self.org_id):
                self.logger.error("Not deleting record %s: it belongs to another org", record_id)
                return False
            connector_id = (existing or {}).get("connectorId")
            if not connector_id:
                return False
            await self._remember_deleted_code_files([{**existing, "_key": record_id}])
            # The record alone, as the hard delete removes only its vertex.
            await self.on_records_soft_deleted(
                [record_id], connector_id, delete_source=DeleteSource.CONNECTOR, follow=()
            )
            return True
        # Connector per-record delete with no PARENT_CHILD / ATTACHMENT walk: the
        # connector owns its hierarchy. The provider's single-record delete takes
        # every edge and the isOfType type doc in one transaction. Children
        # survive, re-pointed at what the record hung under, so they are
        # gathered first. explicit=True because Neo4j commits each statement on
        # its own otherwise, and a parent-edge delete that landed alone left the
        # record live and searchable but in no folder.
        result: dict | None = None
        trashed = published = False
        # Before the transaction: it reads and writes on its own connection.
        await self._remember_deleted_code_files([record_id])
        async with self._delete_transaction(explicit=True) as tx_store:
            # A failed read must raise: None would read as "already gone", and
            # the caller does not deliver this delete again. The value is the
            # stored document; Record attributes have no virtualRecordId.
            existing = await tx_store.get_record_by_key(record_id, raise_on_error=True) or {}
            if existing and _owned_elsewhere(existing, self.org_id):
                self.logger.error("Not deleting record %s: it belongs to another org", record_id)
                return False
            trashed = bool(existing) and not is_live_record(existing)
            if not trashed:
                orphans = await self._collect_orphans(tx_store, existing, record_id)
                result = await tx_store.delete_single_record(record_id)
                if not (result or {}).get("success", False):
                    _stats_sink().records[RecordOutcome.FAILED] += 1
                    # The provider answers a failure rather than raising; raising
                    # rolls back the orphan edits already made in this transaction.
                    raise RuntimeError(
                        f"Deleting record {record_id} failed: {(result or {}).get('reason')}"
                    )
                await self._reparent_orphans(tx_store, orphans, existing.get("connectorId"))
                published = await self._publish_with_commit(tx_store, self._delete_messages((result or {}).get("eventData")))
        if not trashed:
            _note_removed(existing.get("connectorId"), _counted((result or {}).get("deleted_records")))
        if trashed:
            # Turning the trash off changes new deletes only: what is already
            # there stays for the purge, on its schedule.
            return True
        _count_deleted(result)
        await self._publish_delete_events((result or {}).get("eventData"), published=published)
        # A record that was never indexed has no deleteRecord event, but has a title point.
        await self._publish_record_titles(deletes=[(record_id, existing.get("connectorId") or None)])
        return False

    async def clear_projected_properties(self, record_ids: list[str]) -> int:
        """Drop the projected property values of records a connector rewrote while their source time stayed put.

        Their projection still reads as current, so neither indexing nor the sweep would replace what an older
        connector version projected; once cleared the sweep projects them again from the stored record
        (``projection.clear_projection``). Returns how many held a projection. Raises on a failed read or write.
        """
        graph_provider = getattr(self.data_store_provider, "graph_provider", None)
        if graph_provider is None or not record_ids:
            return 0
        docs = await graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORDS.value, "_key", list(dict.fromkeys(record_ids)), raise_on_error=True,
        )
        cleared = 0
        for doc in docs or []:
            if await clear_projection(graph_provider, doc):
                cleared += 1
        if cleared:
            log_event(self.logger, "record_projection.cleared", cleared_count=cleared, record_count=len(record_ids))
        return cleared

    async def _remember_deleted_code_files(self, records: list[dict] | list[str]) -> None:
        """Keep what each code file about to be deleted defined, so the edge build
        that follows can stay incremental (see ``code_graph.deleted_files``).

        Takes record documents, or ids to read them by. Never raises.
        """
        graph_provider = getattr(self.data_store_provider, "graph_provider", None)
        if graph_provider is None or not records:
            return
        if isinstance(records[0], str):
            try:
                records = await graph_provider.get_nodes_by_field_in(
                    CollectionNames.RECORDS.value, "_key", list(records),
                    return_fields=["_key", "orgId", "connectorId", "connectorName",
                                   "recordGroupId", "recordType"],
                )
            except Exception:
                self.logger.warning("Could not read records about to be deleted; deleted code "
                                    "files among them will ask for a full code edge build",
                                    exc_info=True)
                return
        await deleted_files.remember(
            graph_provider, [r for r in records or () if not _owned_elsewhere(r, self.org_id)], self.logger,
        )

    @retry_on_deadlock()
    async def on_records_detached_from_parent(self, record_ids: list[str]) -> None:
        """Clear the parent link of records whose parent is being deleted without them.

        Browse lists a record at its group's root only when it has no parent, so a
        survivor still pointing at a deleted parent would vanish from it until the
        source rewrote the record. Raises when any record was not updated.
        """
        if not record_ids:
            return
        # A re-index started before a sync does not move records over what the sync saved.
        async with self._sync_transaction(explicit=True) as tx_store:
            # Clearing the field alone would leave each record hanging off the
            # parent's hierarchy and inheritance edges, which go with the parent:
            # it is re-pointed the way a deleted record's children are.
            orphans: dict[str, list[dict]] = {}
            above: dict[str, Record | None] = {}
            from_above: dict[str, bool] = {}
            for record_id in record_ids:
                doc = await tx_store.get_record_by_key(record_id, raise_on_error=True) or {}
                connector_id = doc.get("connectorId")
                parent_external_id = doc.get("externalParentId")
                if not connector_id or not parent_external_id:
                    continue
                parent = await tx_store.get_record_by_external_id(
                    connector_id=connector_id, external_id=parent_external_id,
                )
                if parent is None:
                    continue
                if parent.id not in above:
                    above[parent.id] = await self._record_above(
                        tx_store, connector_id, parent.parent_external_record_id
                    )
                    from_above[parent.id] = await self._unlicensed(connector_id, tx_store=tx_store) and await self._access_from_above(
                        tx_store, await tx_store.get_record_by_key(parent.id, raise_on_error=True) or {}, above[parent.id],
                    )
                orphan = await self._cut_from_parent(
                    tx_store, record_id, doc.get("recordGroupId"), parent.id, new_parent=above[parent.id]
                )
                if orphan:
                    orphan["access_from_above"] = from_above[parent.id] and parent.record_group_id == doc.get("recordGroupId")
                    orphans.setdefault(connector_id, []).append(orphan)
            updated = await tx_store.batch_update_nodes(
                [{"id": record_id, "externalParentId": None} for record_id in record_ids],
                CollectionNames.RECORDS.value,
            )
            if updated is False:
                raise RuntimeError(f"Could not detach {len(record_ids)} records from their deleted parent")
            for connector_id, cut in orphans.items():
                await self._reparent_orphans(tx_store, cut, connector_id)

    async def detach_live_children_of_trashed(self, parent_ids: list[str]) -> dict[str, int]:
        """Re-point the live PARENT_CHILD children of trashed records at the nearest
        live record above, or their group, the way a hard delete of the parent does.

        A live child would otherwise hold its trashed parent from the purge for
        ever. Each parent goes in its own transaction, which re-reads it and skips
        it when a restore brought it back. Returns ``{"parents": n, "children": m}``.
        """
        parents = children = 0
        touched: set[tuple[str, Optional[str]]] = set()
        for parent_id in dict.fromkeys(parent_ids):
            moved, connector_id, org_id = await self._detach_live_children(parent_id)
            if moved:
                parents += 1
                children += moved
                touched.add((connector_id, org_id))
        for connector_id, org_id in touched:
            await notify_kb_records_changed(connector_id, org_id)
        return {"parents": parents, "children": children}

    @retry_on_deadlock()
    async def _detach_live_children(self, parent_id: str) -> tuple[int, Optional[str], Optional[str]]:
        records = CollectionNames.RECORDS.value
        async with self.data_store_provider.transaction(explicit=True) as tx_store:
            doc = await tx_store.get_record_by_key(parent_id, raise_on_error=True)
            if not doc or is_live_record(doc):
                return 0, None, None
            connector_id = doc.get("connectorId")
            external_id = doc.get("externalRecordId")
            if not connector_id or not external_id:
                return 0, None, None
            live = await tx_store.get_records_by_parent(
                connector_id, external_id, visibility=RecordVisibility.LIVE,
            )
            if not live:
                return 0, None, None
            new_parent = await self._nearest_live_above(tx_store, connector_id, doc.get("externalParentId"))
            orphans = [
                orphan for child in live
                if (orphan := await self._cut_from_parent(
                    tx_store, child.id, child.record_group_id, parent_id, new_parent=new_parent,
                    # A knowledge base item with no live folder above goes to the root, under the app.
                    app_id=connector_id if child.origin == OriginTypes.UPLOAD else None,
                ))
            ]
            updated = await tx_store.batch_update_nodes(
                [{"id": child.id, "externalParentId": None} for child in live], records,
            )
            if updated is False:
                raise RuntimeError(f"Could not detach {len(live)} live records from trashed parent {parent_id}")
            await self._reparent_orphans(tx_store, orphans, connector_id)
        self.logger.debug(
            "Detached %d live record(s) from trashed parent %s so it can be purged", len(live), parent_id,
        )
        return len(live), connector_id, doc.get("orgId") or self.org_id

    async def _nearest_live_above(
        self, tx_store: TransactionStore, connector_id: str, parent_external_id: Optional[str],
    ) -> Optional[Record]:
        """The nearest live record up the chain from ``parent_external_id``, or None for the group."""
        for _ in range(_MAX_ANCESTOR_HOPS):
            above = await self._record_above(tx_store, connector_id, parent_external_id)
            if above is None or is_live_record(above):
                return above
            parent_external_id = above.parent_external_record_id
        return None

    async def _records_above_survivors(
        self, tx_store: TransactionStore, record_ids: list[str], connector_id: str,
    ) -> tuple[dict[str, str], dict[str, Record | None]]:
        """Read before a delete that keeps PARENT_CHILD children: for each such
        child the root it hangs under, and for each of those roots the record
        above it. Neither can be read once the root is gone."""
        root_of_child: dict[str, str] = {}
        above_root: dict[str, Record | None] = {}
        for root_id in record_ids:
            doc = await tx_store.get_record_by_key(root_id, raise_on_error=True) or {}
            external_id = doc.get("externalRecordId")
            if not external_id:
                continue
            children = list(await tx_store.get_records_by_parent(
                connector_id, external_id, visibility=RecordVisibility.ALL
            ))
            if not children:
                continue
            for child in children:
                root_of_child[child.id] = root_id
            above_root[root_id] = await self._record_above(
                tx_store, connector_id, doc.get("externalParentId")
            )
        return root_of_child, above_root

    async def _roots_with_access_from_above(
        self, tx_store: TransactionStore, connector_id: str, above_root: dict[str, Record | None],
    ) -> dict[str, str | None]:
        """Of the roots a delete takes, those ``_access_from_above`` holds for, with their group. Read before the delete,
        and only for an unlicensed connector: no other asks (``_reparent_orphans``)."""
        if not above_root or not await self._unlicensed(connector_id, tx_store=tx_store):
            return {}
        out: dict[str, str | None] = {}
        for root_id, above in above_root.items():
            doc = await tx_store.get_record_by_key(root_id, raise_on_error=True) or {}
            if doc and await self._access_from_above(tx_store, {**doc, "_key": root_id}, above):
                out[root_id] = doc.get("recordGroupId")
        return out

    @staticmethod
    def _with_surviving_parents(
        orphans: list[dict], root_of_child: dict[str, str],
        above_root: dict[str, Record | None], deleted_ids: set[str],
        from_above: Mapping[str, str | None] | None = None,
    ) -> list[dict]:
        """Each entry with the nearest record above its deleted parent that this
        delete leaves in place, if there is one. ``from_above``
        (``_roots_with_access_from_above``): the entry says so when every deleted
        record between the two is one of them, in the entry's own group."""
        placed: list[dict] = []
        for orphan in orphans:
            root_id = root_of_child.get(orphan.get("record_id"))
            parent = above_root.get(root_id)
            seen: set[str] = set()
            while parent is not None and parent.id in deleted_ids and parent.id not in seen:
                seen.add(parent.id)
                parent = above_root.get(parent.id)
            if parent is not None and parent.id in deleted_ids:
                parent = None
            group_id = orphan.get("record_group_id")
            passed = from_above or {}
            placed.append({**orphan, "parent": parent, "access_from_above": all(
                r in passed and passed[r] == group_id for r in (root_id, *seen)
            )})
        return placed

    @retry_on_deadlock()
    async def on_records_attached_to_parent(self, parent_record_id: str, record_ids: list[str]) -> None:
        """Link records under a parent written in place of a deleted one with the same external id.

        Their stored parent external id already names it; only the edges went with the deleted
        record. Rewriting the records instead would re-index content that hasn't changed. The
        delete hung them off their record group (``_reparent_orphans``); under a record they must
        not keep that edge, and one that inherited from the group inherits from the parent instead
        (not while the connector may not copy access, ``_unlicensed``).
        """
        if not record_ids:
            return
        async with self.data_store_provider.transaction() as tx_store:
            parent = await tx_store.get_record_by_key(parent_record_id, raise_on_error=True)
            if parent is None:
                raise ValueError(f"Parent record {parent_record_id} not found")
            # Raw documents: the parent's group decides whether it lends the record its audience.
            parent_group_id = parent.get("recordGroupId")
            for record_id in record_ids:
                record = await tx_store.get_record_by_key(record_id, raise_on_error=True)
                if record is None:
                    continue
                group_id = record.get("recordGroupId")
                inherited = 0
                if group_id:
                    inherited = await tx_store.link_record_to_group(
                        record_id, group_id, inherit=False, browse_root=False,
                    )
                await self._create_hierarchy_edge(
                    tx_store, parent_record_id, CollectionNames.RECORDS.value,
                    record_id, CollectionNames.RECORDS.value,
                )
                other_group = (
                    not parent.get("isPlaceholder", False)
                    and bool(group_id) and bool(parent_group_id) and parent_group_id != group_id
                )
                if inherited and not other_group and not await self._unlicensed(
                    parent.get("connectorId"), tx_store=tx_store,
                ):
                    await tx_store.create_inherit_permissions_relation_record(record_id, parent_record_id)

    @retry_on_deadlock()
    async def on_records_deleted_cascade(
        self, record_ids: list[str], connector_id: str,
        cascade_children: bool = True,
        within_folder_id: str | None = None,
        *,
        delete_source: DeleteSource = DeleteSource.CONNECTOR,
        deleted_by_user_id: str | None = None,
        include_trashed_roots: bool = False,
        soft_delete: bool | None = None,
    ) -> dict:
        """Recursively delete records — the single delete path for files, folders and
        multi-record deletes, generic across KB and connectors.

        A folder is just a record with children, so there is no folder/file special-casing:
        each root id is deleted together with its whole containment subtree (a leaf yields
        just itself; a folder/container yields all descendants). Scoped by
        ``connectorId == connector_id`` (kb_id for a KB). Returns the provider result
        (counts, deleted/failed) for the HTTP response and publishes one deleteRecord event
        per deleted record that has a virtualRecordId (Qdrant cleanup).

        When *cascade_children* is False, only ATTACHMENT edges are traversed —
        PARENT_CHILD children (e.g. stories under a deleted epic) are left intact.

        With *within_folder_id*, only roots contained in that folder are deleted;
        the check runs in the delete's own transaction, so a record moved out in
        the meantime is kept.

        A root in the trash is refused unless *include_trashed_roots*, for a
        caller removing what the source no longer has.

        With ``ENABLE_SOFT_DELETE`` on, the same set goes to the trash instead
        (``on_records_soft_deleted``); ``delete_source`` and
        ``deleted_by_user_id`` say who sent it there. A root already in the
        trash stays there for the purge, and is reported in ``failed_records``
        unless *include_trashed_roots*: then its live descendants are trashed
        too and it counts as done. With the flag off such a root is handled the
        same way, and only the live ones are deleted.
        A caller that has already read the flag passes it as *soft_delete*, so
        both act on the same answer; ``False`` then takes trashed roots too.
        """
        if not record_ids:
            return {
                "success": True,
                "deleted_records": [],
                "failed_records": [],
                "total_requested": 0,
                "successfully_deleted": 0,
                "failed_count": 0,
            }
        if soft_delete is None:
            soft_delete = await is_soft_delete_enabled(self.config_service)
            if not soft_delete and include_trashed_roots:
                async with self.data_store_provider.transaction() as tx_store:
                    rows = await tx_store.get_nodes_by_field_in(
                        CollectionNames.RECORDS.value, "id", list(record_ids),
                        return_fields=["id", "isDeleted"], raise_on_error=True,
                    )
                trashed = {str(r.get("id") or r.get("_key")) for r in rows if not is_live_record(r)}
                if trashed:
                    results = []
                    for in_trash in (True, False):
                        ids = [i for i in record_ids if (i in trashed) is in_trash]
                        if ids:
                            results.append(await self.on_records_deleted_cascade(
                                ids, connector_id, cascade_children, within_folder_id, delete_source=delete_source,
                                deleted_by_user_id=deleted_by_user_id, include_trashed_roots=True, soft_delete=in_trash,
                            ))
                    return _merged_delete_results(results)
        # Roots only: a code file under a deleted folder is not read here, and its
        # delete event asks for a full code edge build.
        await self._remember_deleted_code_files(list(record_ids))
        if soft_delete:
            try:
                return await self.on_records_soft_deleted(
                    record_ids,
                    connector_id,
                    delete_source=delete_source,
                    deleted_by_user_id=deleted_by_user_id,
                    follow=("PARENT_CHILD", "ATTACHMENT") if cascade_children else ("ATTACHMENT",),
                    within_folder_id=within_folder_id,
                    include_trashed_roots=include_trashed_roots,
                )
            except FolderChangedDuringDelete:
                # The transaction rolled back, so nothing was trashed.
                return {"success": False, "code": 409, "reason": FOLDER_CHANGED_DURING_DELETE_MESSAGE, "eventData": None}
        result: dict | None = None
        for attempt in range(_DELETE_CONFLICT_ATTEMPTS):
            published = False  # only what the committed attempt carried
            try:
                # A re-index started before a sync does not delete or move what the sync saved.
                async with self._delete_transaction(explicit=True) as tx_store:
                    root_of_child: dict[str, str] = {}
                    above_root: dict[str, Record | None] = {}
                    if not cascade_children:
                        root_of_child, above_root = await self._records_above_survivors(
                            tx_store, record_ids, connector_id
                        )
                    from_above = await self._roots_with_access_from_above(tx_store, connector_id, above_root)
                    result = await tx_store.delete_records_recursive(
                        record_ids, connector_id, cascade_children=cascade_children,
                        within_folder_id=within_folder_id, include_trashed_roots=include_trashed_roots,
                    )
                    if not (result or {}).get("success", False):
                        # The provider answers a failure rather than raising, and the
                        # transaction is ours: leaving normally would commit whatever
                        # ran before the failure (Arango rolls back only the failed
                        # query), such as survivors already cut from the deleted parent.
                        raise _DeleteFailed
                    await self._reparent_orphans(tx_store, self._with_surviving_parents(
                        (result or {}).get("reparented") or [], root_of_child, above_root,
                        {d.get("record_id") for d in (result or {}).get("deleted_records") or []}, from_above,
                    ), connector_id)
                    published = await self._publish_with_commit(tx_store, self._delete_messages((result or {}).get("eventData")))
                break
            except _DeleteFailed:
                break
            except ReindexSuperseded:
                raise
            except FolderChangedDuringDelete:
                # The transaction rolled back, so nothing was deleted.
                return {"success": False, "code": 409, "reason": FOLDER_CHANGED_DURING_DELETE_MESSAGE, "eventData": None}
            except Exception as e:
                # Another writer touched a record in the subtree (the indexing
                # status update right after an upload): the rolled-back transaction
                # is simply run again. Anything else is a failed delete, reported
                # below; connector callers go on with their sync. The connector's
                # own document is written as the block closes, and a running sync
                # writes its progress there: losing that write is the same conflict.
                if is_write_conflict(e) or isinstance(e, ScopeGenerationConflict):
                    if attempt < _DELETE_CONFLICT_ATTEMPTS - 1:
                        await asyncio.sleep(0.2 * (attempt + 1))
                        continue
                    # A writer holding the record longer than these quick retries:
                    # retry_on_deadlock waits it out with a longer backoff.
                    raise
                if is_transient_conflict(e):
                    # A Neo4j deadlock: retry_on_deadlock runs the method again.
                    raise
                if isinstance(e, UndeclaredEdgeCollectionsError):
                    # The store has remembered the collections: retry_on_deadlock runs the method again, with them declared.
                    raise
                result = {"success": False, "reason": str(e)}
                break
        if not (result or {}).get("success", False):
            # Connector callers go on with their sync; this is where a failed
            # delete shows.
            self.logger.error(
                "Deleting %d record(s) of %s failed: %s",
                len(record_ids), connector_id, (result or {}).get("reason"),
            )
            _stats_sink().records[RecordOutcome.FAILED] += len(record_ids)
        else:
            _count_deleted(result)
            if delete_source == DeleteSource.CONNECTOR:
                _note_removed(connector_id, _counted((result or {}).get("deleted_records")))
        if (result or {}).get("successfully_deleted"):
            # Before publishing: the transaction has committed, so the records are
            # already gone, and _publish_delete_events can fail. Invalidating
            # afterwards would leave the cache serving deleted records until the
            # TTL expired whenever publication threw. A concurrent read that
            # repopulates between these two lines reads post-delete state, so
            # moving this earlier cannot cache anything stale.
            #
            # No-ops unless connector_id is a KB; connectors invalidate on sync
            # completion instead, so a mid-sync delete does not thrash the cache.
            await notify_kb_records_changed(connector_id, getattr(self, "org_id", None) or None)
        unpublished_record_ids = await self._publish_delete_events((result or {}).get("eventData"), published=published)
        await self._publish_record_titles(deletes=[
            (d["record_id"], connector_id)
            for d in (result or {}).get("deleted_records") or []
            if isinstance(d, dict) and d.get("record_id")
        ])
        if unpublished_record_ids:
            result = dict(result or {})
            result["vectorCleanupPending"] = True
            result["vectorCleanupFailedRecordIds"] = unpublished_record_ids
        return result


    async def on_sql_records_deleted(
        self,
        record_ids: list[str],
        connector_id: str,
        *,
        table_record_id: str | None = None,
    ) -> list[str]:
        """Delete SQL table or column records and everything built from them.

        Returns the id of every record removed; a table takes its columns
        with it. The records' edges and type nodes go with them, and their
        vectors through the usual deleteRecord events. Raises when the
        delete fails.

        ``table_record_id`` is the table the columns in ``record_ids`` belong
        to, when only columns are removed.
        """
        if not record_ids:
            return []
        # The source no longer has them, so one already in the trash still goes:
        # refused, it would read as deleted and never be tried again.
        result = await self.on_records_deleted_cascade(record_ids, connector_id, include_trashed_roots=True)
        if not (result or {}).get("success"):
            raise RuntimeError(
                f"Could not delete {len(record_ids)} record(s) of connector {connector_id}: "
                f"{(result or {}).get('reason')}"
            )
        return [
            str(row["record_id"]) for row in result.get("deleted_records") or [] if row.get("record_id")
        ]

    async def sql_tables_to_relate_again(
        self, table_ids: list[str], *, column_ids: list[str] | None = None,
    ) -> set[str]:
        """Record ids of the tables whose relations depend on these tables, or
        on these columns of one table, and need working out again once they go.

        Declared foreign keys are read from the source on every sync, so by
        default there are none.
        """
        return set()

    async def on_sql_table_renamed(self, table_record_id: str) -> None:
        """A table, or one of its columns, was renamed; its records already
        carry the new names. Nothing else to update by default."""

    async def on_sql_records_renamed(self, table_record_ids: list[str], connector_id: str) -> None:
        """The tables a sync renamed, or whose columns it renamed, all at once
        after the sync. Raises when they cannot be handled, so the connector
        reports them as restructured instead. Nothing to do by default."""

    async def on_sql_record_groups_deleted(self, record_group_ids: list[str], connector_id: str) -> None:
        """Record groups (schemas) a sync deleted with ``on_record_group_deleted``.
        Nothing else to clean up by default."""

    async def get_typed_records_by_ids(
        self, record_ids: list[str], *, raise_on_error: bool = False,
    ) -> dict[str, Record]:
        """Records by id as their subclasses (SQLColumnRecord, ...), which carry the
        fields plain records lack. An id that cannot be read is left out; a failed
        query reads as none, or raises with ``raise_on_error``."""
        if not record_ids:
            return {}
        return await self.data_store_provider.graph_provider.get_typed_records_batch(
            record_ids, raise_on_error=raise_on_error,
        ) or {}

    async def move_incoming_relations(self, from_record_id: str, to_record_id: str) -> int:
        """Move every link into a stand-in record onto the record that replaces it;
        returns how many moved."""
        return await move_incoming_relations(
            self.data_store_provider.graph_provider, from_record_id=from_record_id, to_record_id=to_record_id,
        )

    @retry_on_deadlock()
    async def on_records_soft_deleted(
        self,
        record_ids: list[str],
        connector_id: str,
        *,
        delete_source: DeleteSource,
        deleted_by_user_id: str | None = None,
        follow: tuple[str, ...] = ("PARENT_CHILD", "ATTACHMENT"),
        within_folder_id: str | None = None,
        include_trashed_roots: bool = False,
    ) -> dict:
        """Move records and their subtree to the trash, as one batch.

        Every record the action reaches shares one ``deleteBatchId``, so a
        restore brings back exactly that set. Nodes, edges, permissions and
        files stay, and so do the vectors: search drops trashed records through
        the access check, and the purge removes the vectors with the rest.
        """
        batch_id = str(uuid.uuid4())
        async with self._delete_transaction() as tx_store:
            result = await tx_store.soft_delete_records(
                record_ids,
                connector_id,
                delete_source=DeleteSource(delete_source).value,
                batch_id=batch_id,
                deleted_by_user_id=deleted_by_user_id,
                follow=follow,
                within_folder_id=within_folder_id,
                include_trashed_roots=include_trashed_roots,
            )
        result = dict(result)
        result["deleted_records"] = result.get("soft_deleted_records", [])
        result["softDeleted"] = True
        _count_deleted(result)
        if DeleteSource(delete_source) == DeleteSource.CONNECTOR:
            _note_removed(connector_id, _counted(result["deleted_records"]))
        await self._finish_soft_delete(
            connector_id=connector_id,
            org_id=result.get("org_id"),
            marked=len(result["deleted_records"]),
            record_ids=[r["record_id"] for r in result["deleted_records"] if r.get("record_id")],
            delete_source=delete_source,
        )
        return result

    async def _finish_soft_delete(
        self,
        *,
        connector_id: str,
        org_id: str | None,
        marked: int,
        record_ids: list[str],
        delete_source: DeleteSource,
    ) -> None:
        """After the trash transaction commits: count it and refresh the search caches."""
        platform_events.emit("record.soft_deleted", source=DeleteSource(delete_source).value, count=marked)
        if marked:
            await notify_kb_records_changed(connector_id, org_id)
            await self._access_changed([connector_id], org_id)
        await self._publish_record_titles(deletes=[(rid, connector_id) for rid in record_ids])

    @staticmethod
    def _reindex_event_payload(
        record: Record,
        *,
        vector_db_only: bool,
        stages: list[str] | None = None,
        stage_rev: str | None = None,
        selected: bool = False,
        automatic: bool = False,
    ) -> dict:
        payload = {**record.to_kafka_record(), "forceReindex": True}
        if automatic:
            payload["automatic"] = True
        if user_forced_reindex():
            # A user's Force reindex: every stored paid result is bypassed and paid for again. The platform's own
            # reindexes of unchanged records (a policy change) keep reusing them.
            payload["refreshPaidOutputs"] = True
            if (intent_id := user_forced_intent_id()) and refresh_intent.write_enabled():
                # The refresh's identity, the same one the walk stored on the record: a re-send keeps it.
                payload["refreshIntentId"] = intent_id
        if record.virtual_record_id:
            payload.setdefault("virtualRecordId", record.virtual_record_id)
        if vector_db_only:
            payload["vectorDbOnly"] = True
        if stages:
            payload["stages"] = list(stages)
            if selected:
                # Null for a record selected with no revision: it has moved on once it has one.
                payload["stageRev"] = stage_rev or None
        return payload

    @retry_on_deadlock()
    async def reindex_existing_records(
        self,
        records: list[Record],
        *,
        vector_db_only: bool = False,
        stages: list[str] | None = None,
        stage_revisions: Mapping[str, str | None] | None = None,
        automatic: bool = False,
        unconfirmed: set[str] | None = None,
    ) -> list[str]:
        """
        Publish reindex events for existing records without DB operations.
        Used for reindexing functionality where records already exist in DB.
        This method publishes reindexRecord events to trigger re-indexing in the indexing service.

        Args:
            records: List of properly typed Record instances (FileRecord, MailRecord, etc.)
            vector_db_only: When True, indexing reloads blob content and re-embeds
                without re-parsing the source.
            stages: When given, indexing re-runs only these pipeline stages for each
                record's current revision; the record stays searchable.
            stage_revisions: Record id -> the revision its stages were selected on (None
                when it had none). A record that has moved to another revision by the time
                indexing reads the event is left to that revision's own stages.
            automatic: Nobody asked for these runs: a record whose automatic indexing is
                turned off before its event is read is left off.
            unconfirmed: When given, filled with the ids whose event may or may not
                have reached the broker; they are not among the returned ids.

        Returns:
            The ids whose reindex event reached the broker.
        """
        try:
            if not records:
                self.logger.debug("No records to reindex")
                return []

            existing_keys = await self.data_store_provider.get_existing_record_keys(
                [r.id for r in records]
            )

            to_publish: list[Record] = []
            missing = 0
            skipped_records = 0
            for record in records:
                if record.id not in existing_keys:
                    self.logger.warning(
                        f"Skipping reindex for record {record.id} ({record.record_name}): "
                        f"record not found in database"
                    )
                    missing += 1
                    continue
                if record.is_internal:
                    self.logger.debug(f"Skipping reindex event for internal record {record.id}")
                    skipped_records += 1
                    continue
                if record.is_placeholder:
                    self.logger.debug(f"Skipping reindex event for placeholder record {record.id}")
                    skipped_records += 1
                    continue
                to_publish.append(record)

            if not to_publish:
                return []

            acked = await self.messaging_producer.send_messages(
                _record_events_topic(len(to_publish)),
                [
                    (
                        record.id,
                        {
                            "eventType": "reindexRecord",
                            "timestamp": get_epoch_timestamp_in_ms(),
                            # An explicit reindex must re-run even when the record is
                            # already COMPLETED; without this the consumer's
                            # already-indexed guard skips it and reindex silently
                            # does nothing for a healthy corpus.
                            "payload": self._reindex_event_payload(
                                record,
                                vector_db_only=vector_db_only,
                                stages=stages,
                                stage_rev=(stage_revisions or {}).get(record.id),
                                selected=record.id in (stage_revisions or {}),
                                automatic=automatic,
                            ),
                        },
                    )
                    for record in to_publish
                ],
            )

            # Only records whose event actually reached the broker may be marked
            # QUEUED; marking a failed publish would strand the record, since nothing
            # consumes QUEUED.
            published_ids = [r.id for r, ok in zip(to_publish, acked) if ok]
            if unconfirmed is not None:
                unconfirmed.update(r.id for r, ok in zip(to_publish, acked) if ok is SEND_UNCONFIRMED)
            if not stages:
                # A stage re-run leaves the record searchable; only its stages are queued.
                await self._mark_queued_after_publish(published_ids)

            self.logger.debug(
                f"Published reindex events for {len(published_ids)} records; "
                f"skipped {skipped_records} internal, {missing} missing, "
                f"{len(to_publish) - len(published_ids)} failed to publish"
            )
            return published_ids
        except Exception as e:
            self._log_failure(f"Failed to publish reindex events: {str(e)}", e)
            raise e

    async def set_content_states(self, connector_id: str, states: Mapping[str, ContentState]) -> int:
        """Store each record's content state (record id -> state) where it holds another one, and only on this
        connector's records: per ``CONTENT_STATE_BATCH`` records, one read of what is stored, then one batched write,
        which moves each written record's change marker so the record index sees it. Returns how many changed; a failed
        read or write raises, so the caller can hold its checkpoint, and the batches before it stay written. Nothing is
        written while ``CONTENT_STATE_WRITE`` is off."""
        if not content_state.CONTENT_STATE_WRITE or not states:
            return 0
        graph = self.data_store_provider.graph_provider
        records = CollectionNames.RECORDS.value
        ids = sorted(states)
        changed_total = written_total = 0
        for start in range(0, len(ids), CONTENT_STATE_BATCH):
            batch = ids[start:start + CONTENT_STATE_BATCH]
            stored = await graph.get_nodes_by_field_in(
                records, "_key", batch, return_fields=["_key", CONTENT_STATE_PROPERTY], raise_on_error=True,
            )
            held = {str(node.get("_key")): node.get(CONTENT_STATE_PROPERTY) for node in stored}
            changed = {
                record_id: {CONTENT_STATE_PROPERTY: states[record_id].value}
                for record_id in batch if record_id in held and held[record_id] != states[record_id].value
            }
            if not changed:
                continue
            written = await graph.update_nodes_if(records, changed, [Cond("connectorId", EQ, connector_id)])
            changed_total += len(changed)
            written_total += len(written)
        if changed_total:
            log_event(self.logger, "content_state.written", level=logging.DEBUG, connector_id=connector_id,
                      asked=len(states), changed=changed_total, written=written_total)
        return written_total

    def note_kept_records(self, connector_id: str, record_ids: list[str], *, access_read: bool = False) -> None:
        """Note records a connector keeps as stored without writing them as seen by the full
        sync in progress, if any, so the unlink after that sync leaves them alone.

        What a full sync keeps unread holds a licence access limit (``access_kept_unread``), here and
        in the other ``note_kept_*`` methods. ``access_read=True`` only when they are read through a
        parent or group whose access this sync wrote: one that has a grant of its own, or is shared
        into another group, still holds the limit. See ``note_records_grants_read`` for those."""
        for record_id in record_ids:
            self._note_full_sync_seen(connector_id, CollectionNames.RECORDS.value, record_id)
            self._note_full_sync_seen(connector_id, ACCESS_PLACED if access_read else INHERITANCE_KEPT, record_id)

    def note_records_grants_read(self, connector_id: str, record_ids: Iterable[str]) -> None:
        """Note that the full sync in progress, if any, settled every grant these stored records have of their own, by
        other means than a write of the whole list (``access_kept_unread``). Not what they inherit, and they do not
        count as seen."""
        for record_id in record_ids:
            self._note_full_sync_seen(connector_id, GRANTS_READ, record_id)

    def note_kept_user_groups(
        self, connector_id: str, groups: list[AppUserGroup], *, access_read: bool = False
    ) -> None:
        """Note user groups a connector keeps as stored without writing them as seen by the
        full sync in progress, if any, so the unlink after that sync keeps their members.
        ``access_read``: this sync read their members, and they are the stored ones."""
        for group in groups:
            self._note_full_sync_seen(connector_id, CollectionNames.GROUPS.value, group.id)
            if access_read:
                self._note_access_read(connector_id, CollectionNames.GROUPS.value, group.id)

    async def note_kept_user_group(
        self, connector_id: str, external_group_id: str, *, access_read: bool = False
    ) -> None:
        """Note one stored user group whose members could not be read in full, so its stored
        members stay and the unlink after the full sync in progress, if any, leaves it alone.
        Every stored copy with that external id is noted, as in finish_full_sync_memberships:
        older syncs wrote one copy per run, and grants may sit on any of them.
        ``access_read``: as in ``note_kept_user_groups``. A lookup that fails raises."""
        if self._full_sync_run(connector_id) is None:
            return
        groups = CollectionNames.GROUPS.value
        async with self.data_store_provider.transaction() as tx_store:
            copies = await tx_store.get_nodes_by_filters(
                groups, {"connectorId": connector_id, "externalGroupId": external_group_id}, raise_on_error=True
            )
        for doc in copies or []:
            self._note_full_sync_seen(connector_id, groups, doc.get("_key") or doc.get("id"))
            if access_read:
                self._note_access_read(connector_id, groups, doc.get("_key") or doc.get("id"))

    async def note_kept_record_group(self, connector_id: str, external_group_id: str) -> None:
        """Note a record group a connector keeps as stored without writing it as seen by the
        full sync in progress, if any, so the unlink after that sync keeps the links its
        records have into it. A lookup that fails raises."""
        if self._full_sync_run(connector_id) is None:
            return
        async with self.data_store_provider.transaction() as tx_store:
            group = await tx_store.get_record_group_by_external_id(connector_id, external_group_id)
        if group is not None:
            self._note_full_sync_seen(connector_id, CollectionNames.RECORD_GROUPS.value, group.id)

    async def principal_is_stored(self, entity: str, connector_id: str, external_id: str) -> bool:
        """Whether this connector's ``user_group`` or ``role`` ``external_id`` has a node, with members or without: what a
        grant to it needs. Read only, so unlike ``has_stored_permissions(keep=True)`` it never shields a principal the source
        no longer lists from the unlink after a full sync. A read that fails raises."""
        async with self.data_store_provider.transaction() as tx_store:
            if entity == "user_group":
                node = await tx_store.get_user_group_by_external_id(connector_id, external_id, raise_on_error=True)
            elif entity == "role":
                node = await tx_store.get_app_role_by_external_id(connector_id, external_id, raise_on_error=True)
            else:
                raise ValueError(f"Unknown entity {entity!r}")
        return node is not None

    async def has_stored_permissions(
        self, entity: str, connector_id: str, external_id: str, *, keep: bool = False
    ) -> bool:
        """Whether this connector's record group, user group or role ``external_id`` has
        permission edges stored.

        For a connector that must not replace stored access with a list it could not read
        in full. ``entity`` is ``record_group``, ``user_group`` or ``role``. A read that
        fails raises: taken for "nothing stored", it would let a partial list replace the
        stored one.

        ``keep=True`` is for a caller that holds the node back when it is stored: the node is
        then noted as seen by the full sync in progress, if any, so the unlink after that
        sync leaves the kept edges alone. So are the groups and roles its stored edges come
        from: a kept access list still names them (a renamed Jira project's grants name roles
        under its old key, which this sync does not write), and an unseen one would lose
        its members and its edge into this node.
        """
        async with self.data_store_provider.transaction() as tx_store:
            if entity == "record_group":
                # Raises when the lookup cannot be read; None means there is no such group.
                node = await tx_store.get_record_group_by_external_id(connector_id, external_id)
                collection = CollectionNames.RECORD_GROUPS.value
            elif entity == "user_group":
                node = await tx_store.get_user_group_by_external_id(connector_id, external_id, raise_on_error=True)
                collection = CollectionNames.GROUPS.value
            elif entity == "role":
                node = await tx_store.get_app_role_by_external_id(connector_id, external_id, raise_on_error=True)
                collection = CollectionNames.ROLES.value
            else:
                raise ValueError(f"Unknown entity {entity!r}")
            if node is None:
                return False
            edges = await tx_store.get_edges_to_node(
                f"{collection}/{node.id}", CollectionNames.PERMISSION.value, raise_on_error=True
            )
        if edges and keep:
            self._note_full_sync_seen(connector_id, collection, node.id)
            kept_sources = {CollectionNames.GROUPS.value, CollectionNames.ROLES.value}
            for edge in edges:
                if edge.get("_from"):
                    from_collection, _, from_id = edge["_from"].partition("/")
                else:
                    from_collection, from_id = edge.get("from_collection", ""), edge.get("from_id", "")
                if from_collection in kept_sources and from_id:
                    self._note_full_sync_seen(connector_id, from_collection, from_id)
        return bool(edges)

    async def _drop_stale_group_parents(
        self, tx_store: TransactionStore, group_id: str, keep: str | None,
    ) -> None:
        """Remove the membership, hierarchy and inheritance edges to a parent
        group this group no longer has. Left in place, a moved group lists under
        both parents and inherits from both, and one that lost its parent never
        becomes top-level again."""
        belongs_to = await tx_store.get_edges_from_node(
            f"{CollectionNames.RECORD_GROUPS.value}/{group_id}", CollectionNames.BELONGS_TO.value,
        )
        for parent_id in {record_group_id_from_edge(edge) for edge in belongs_to} - {None, keep}:
            await tx_store.delete_edge(
                group_id, CollectionNames.RECORD_GROUPS.value,
                parent_id, CollectionNames.RECORD_GROUPS.value, CollectionNames.BELONGS_TO.value,
            )
            await tx_store.delete_edge(
                parent_id, CollectionNames.RECORD_GROUPS.value,
                group_id, CollectionNames.RECORD_GROUPS.value, CollectionNames.NODE_RELATIONS.value,
            )
            await tx_store.delete_edge(
                group_id, CollectionNames.RECORD_GROUPS.value,
                parent_id, CollectionNames.RECORD_GROUPS.value, CollectionNames.INHERIT_PERMISSIONS.value,
            )

    @retry_on_deadlock()
    async def on_new_record_groups(self, record_groups: list[tuple[RecordGroup, list[Permission] | None]]) -> None:
        """Upsert record groups with their grants. ``None`` for a group's grants
        means unknown (the connector could not read them): the stored grants are
        kept. ``[]`` means the source has none, and the stored ones are removed."""
        # Most connectors have no dedicated "space renamed"/"project renamed"
        # webhook (Dropbox's team_folder_rename -> update_record_group_name
        # is the only one that does); everyone else re-pushes the group's
        # current name on every sync, and a name change surfaces right here,
        # in the "existing_record_group is not None" branch below. Without
        # this pending_moves wiring, that silently renamed every blob under
        # the group's records/<connector_id>/<group_name>/... prefix with no
        # relocation -- the graph moved on, storage didn't.
        pending_moves: list[PendingMove] = []
        rewritten: set[str] = set()
        try:
            if not record_groups:
                self.logger.warning("on_new_record_groups received an empty list; skipping processing.")
                return
            # Unlicensed: None, the connector's own "could not read them", keeps the stored grants, and the stored
            # access rule stays too (below), as for a gated record.
            gated_groups: set[int] = set()
            for rg, _ in record_groups:
                if await self.skips_permission_writes(rg.connector_id):
                    gated_groups.add(id(rg))
            record_groups = [(rg, None if id(rg) in gated_groups else permissions) for rg, permissions in record_groups]

            async with self._sync_transaction() as tx_store:
                # Snapshot old hierarchical prefixes for renamed groups
                # BEFORE any upserts mutate ancestor group names.
                # Sequential: an ArangoDB stream transaction does not support
                # overlapping requests on the same transaction id.
                old_prefix_snapshot: dict[str, str | None] = {}
                moved_groups: list[tuple[RecordGroup, str]] = []
                storage_cleanup = self._get_storage_cleanup()
                if storage_cleanup:
                    for rg, _ in record_groups:
                        existing = await tx_store.get_record_group_by_external_id(
                            connector_id=rg.connector_id,
                            external_id=rg.external_group_id,
                        )
                        if not existing or (
                            existing.name == rg.name
                            and existing.parent_external_group_id == rg.parent_external_group_id
                        ):
                            continue
                        try:
                            old_prefix_snapshot[rg.external_group_id] = (
                                await storage_cleanup.build_record_group_hierarchical_prefix(
                                    existing.id,
                                    rg.connector_id,
                                    override_leaf_name=existing.name,
                                    transaction=tx_store.txn,
                                )
                            )
                        except Exception as e:
                            self.logger.warning(
                                "Snapshot: failed to capture old prefix for group %s: %s",
                                existing.id, str(e),
                            )

                for record_group, permissions in record_groups:
                    record_group.org_id = self.org_id

                    self.logger.debug(f"Processing record group: {record_group.id}")
                    existing_record_group = await tx_store.get_record_group_by_external_id(
                        connector_id=record_group.connector_id,
                        external_id=record_group.external_group_id
                    )
                    if existing_record_group is not None:
                        rewritten.add(record_group.connector_id)

                    old_group_name: str | None = None
                    parent_changed = (
                        existing_record_group is not None
                        and existing_record_group.parent_external_group_id
                        != record_group.parent_external_group_id
                    )

                    if existing_record_group is None:
                        record_group.id = str(uuid.uuid4())
                        self.logger.debug(f"Creating new record group with id: {record_group.id}")
                    else:
                        old_group_name = existing_record_group.name
                        record_group.id = existing_record_group.id
                        # Read in this transaction: a sync can set the flag, never clear one that was stored since its own read
                        # (the repository browse migration sets it once the group's files are listed elsewhere).
                        record_group.access_only = bool(existing_record_group.access_only or record_group.access_only)
                        if id(record_group) in gated_groups:
                            record_group.access_rule = existing_record_group.access_rule
                            # The kept grants were written for the kept model: a group granted to fewer people
                            # than its subtree must not start opening that subtree.
                            record_group.permission_model = existing_record_group.permission_model
                        self.logger.debug(f"Updating existing record group with id: {record_group.id}")
                        # Ensure update timestamp is fresh for the edge
                        record_group.updated_at = get_epoch_timestamp_in_ms()

                    # 1. Upsert the record group document
                    await tx_store.batch_upsert_record_groups([record_group])
                    self._note_full_sync_seen(
                        record_group.connector_id, CollectionNames.RECORD_GROUPS.value, record_group.id
                    )
                    if permissions is not None:
                        self._note_access_read(
                            record_group.connector_id, CollectionNames.RECORD_GROUPS.value, record_group.id
                        )
                    elif id(record_group) not in gated_groups:
                        # Its grants stay as stored; what it inherits is written below.
                        self._note_full_sync_seen(record_group.connector_id, ACCESS_PLACED, record_group.id)

                    if storage_cleanup and old_group_name is not None and (
                        old_group_name != record_group.name or parent_changed
                    ):
                        # Its new prefix is known only once every group in this
                        # batch has its new name and parent edge (below).
                        moved_groups.append((record_group, old_group_name))

                    # 2. Create the BELONGS_TO edge for the organization and connector instance
                    org_relation = {
                        "from_id": record_group.id,
                        "from_collection": CollectionNames.RECORD_GROUPS.value,
                        "to_id": self.org_id,
                        "to_collection": CollectionNames.ORGS.value,
                        "createdAtTimestamp": record_group.created_at,
                        "updatedAtTimestamp": record_group.updated_at,
                        "entityType": "ORGANIZATION",
                    }
                    self.logger.debug(f"Creating BELONGS_TO edge for RecordGroup {record_group.id} to Org {self.org_id}")
                    await tx_store.batch_create_edges(
                        [org_relation], collection=CollectionNames.BELONGS_TO.value
                    )

                    parent_record_group = None
                    if record_group.parent_external_group_id:
                        parent_record_group = await tx_store.get_record_group_by_external_id(
                            connector_id=record_group.connector_id,
                            external_id=record_group.parent_external_group_id
                        )
                        if parent_record_group is None:
                            # Create placeholder parent record group, closed until the real
                            # group syncs with its permissions
                            parent_record_group = RecordGroup(
                                external_group_id=record_group.parent_external_group_id,
                                name=record_group.parent_external_group_id,
                                group_type=record_group.group_type,
                                connector_name=record_group.connector_name,
                                connector_id=record_group.connector_id,
                                org_id=self.org_id,
                                access_rule=AccessRule.RESTRICTED,
                            )
                            await tx_store.batch_upsert_record_groups([parent_record_group])
                            await self._place_stub_group_under_app(tx_store, parent_record_group)
                    elif record_group.parent_record_group_id:
                        parent_record_group = await tx_store.get_record_group_by_id(
                            record_group.parent_record_group_id
                        )
                    if existing_record_group is not None:
                        await self._drop_stale_group_parents(
                            tx_store, record_group.id,
                            keep=parent_record_group.id if parent_record_group else record_group.parent_record_group_id,
                        )

                    if record_group.connector_id and record_group.parent_record_group_id is None and record_group.parent_external_group_id is None:
                        # Only create record group -> app edge when there is no edge to a parent record group
                        record_group_node_id = f"{CollectionNames.RECORD_GROUPS.value}/{record_group.id}"
                        belongs_to_edges = await tx_store.get_edges_from_node(
                            record_group_node_id, CollectionNames.BELONGS_TO.value
                        )
                        has_parent_record_group_edge = any(
                            (e.get("_to") or "").startswith(f"{CollectionNames.RECORD_GROUPS.value}/")
                            for e in belongs_to_edges
                        )
                        if not has_parent_record_group_edge:
                            app_relation = {
                                "from_id": record_group.id,
                                "from_collection": CollectionNames.RECORD_GROUPS.value,
                                "to_id": record_group.connector_id,
                                "to_collection": CollectionNames.APPS.value,
                                "createdAtTimestamp": record_group.created_at,
                                "updatedAtTimestamp": record_group.updated_at,
                            }
                            self.logger.debug(f"Creating BELONGS_TO edge for RecordGroup {record_group.id} to App {record_group.connector_id}")
                            await tx_store.batch_create_edges(
                                [app_relation], collection=CollectionNames.BELONGS_TO.value
                            )

                            # The App is the top of the hierarchy the hub descends, so
                            # the edge runs from App to group, the reverse of BELONGS_TO.
                            await self._create_hierarchy_edge(
                                tx_store, record_group.connector_id, CollectionNames.APPS.value,
                                record_group.id, CollectionNames.RECORD_GROUPS.value,
                            )

                            # A top-level group inherits from its App only when the
                            # connector says so. Safe for a group that is restricted —
                            # it still needs its own grant, so app access alone reveals
                            # nothing — and unsafe otherwise, which is why a Slack
                            # channel must leave inherit_permissions false.
                            inherit_app_relation = {
                                "from_id": record_group.id,
                                "from_collection": CollectionNames.RECORD_GROUPS.value,
                                "to_id": record_group.connector_id,
                                "to_collection": CollectionNames.APPS.value,
                                "createdAtTimestamp": record_group.created_at,
                                "updatedAtTimestamp": record_group.updated_at,
                            }
                            if id(record_group) in gated_groups:
                                pass  # unlicensed: its inherit edge stays as stored
                            elif record_group.inherit_permissions:
                                await tx_store.batch_create_edges(
                                    [inherit_app_relation],
                                    collection=CollectionNames.INHERIT_PERMISSIONS.value,
                                )
                            else:
                                await tx_store.delete_edge(
                                    from_id=record_group.id,
                                    from_collection=CollectionNames.RECORD_GROUPS.value,
                                    to_id=record_group.connector_id,
                                    to_collection=CollectionNames.APPS.value,
                                    collection=CollectionNames.INHERIT_PERMISSIONS.value,
                                )

                    elif record_group.connector_id:
                        # It has a parent group now, so it may have been
                        # top-level on an earlier sync and still hang off the
                        # App. Those edges would let the traversal reach it
                        # without passing the parent's checks. A group that
                        # carries only parent_record_group_id is cleaned up too.
                        await tx_store.delete_edge(
                            record_group.connector_id, CollectionNames.APPS.value,
                            record_group.id, CollectionNames.RECORD_GROUPS.value,
                            CollectionNames.NODE_RELATIONS.value,
                        )
                        for edge_collection in (
                            CollectionNames.INHERIT_PERMISSIONS.value,
                            CollectionNames.BELONGS_TO.value,
                        ):
                            await tx_store.delete_edge(
                                record_group.id, CollectionNames.RECORD_GROUPS.value,
                                record_group.connector_id, CollectionNames.APPS.value,
                                edge_collection,
                            )

                    # 3. Handle User and Group Permissions (from the passed 'permissions' list)
                    if parent_record_group:
                        # The child's edges to its parent are written now; the
                        # parent must not be unlinked as unseen, taking them along.
                        self._note_full_sync_seen(
                            record_group.connector_id, CollectionNames.RECORD_GROUPS.value, parent_record_group.id
                        )
                        self.logger.debug(f"Creating BELONGS_TO edge for RecordGroup {record_group.id} to parent {parent_record_group.id}")

                        # Define the edge document from child to parent RecordGroup
                        parent_relation = {
                            "from_id": record_group.id,
                            "from_collection": CollectionNames.RECORD_GROUPS.value,
                            "to_id": parent_record_group.id,
                            "to_collection": CollectionNames.RECORD_GROUPS.value,
                            "createdAtTimestamp": record_group.created_at,
                            "updatedAtTimestamp": record_group.updated_at,
                            "entityType": "KB",
                        }

                        # Create the edge using the same batch method
                        await tx_store.batch_create_edges(
                            [parent_relation], collection=CollectionNames.BELONGS_TO.value
                        )

                        await self._create_hierarchy_edge(
                            tx_store, parent_record_group.id, CollectionNames.RECORD_GROUPS.value,
                            record_group.id, CollectionNames.RECORD_GROUPS.value,
                        )

                        if id(record_group) in gated_groups:
                            pass  # unlicensed: its inherit edge stays as stored
                        elif record_group.inherit_permissions:
                            inherit_relation = parent_relation.copy()
                            inherit_relation.pop("entityType", None)

                            await tx_store.batch_create_edges(
                                [inherit_relation], collection=CollectionNames.INHERIT_PERMISSIONS.value
                            )
                        else:
                            # A group that stops inheriting must lose the edge, or a
                            # re-sync leaves its access wider than the source's.
                            await tx_store.delete_edge(
                                from_id=record_group.id,
                                from_collection=CollectionNames.RECORD_GROUPS.value,
                                to_id=parent_record_group.id,
                                to_collection=CollectionNames.RECORD_GROUPS.value,
                                collection=CollectionNames.INHERIT_PERMISSIONS.value,
                            )

                    # 4. Handle User and Group Permissions (from the passed 'permissions' list)
                    if not permissions:
                        # None keeps the stored grants (the connector could not read
                        # them); an empty list is a real ACL and clears them.
                        if permissions is not None:
                            await self._write_permission_edges(
                                tx_store, record_group.id, CollectionNames.RECORD_GROUPS.value, [],
                                replace=existing_record_group is not None,
                            )
                        continue

                    record_group_permissions = []
                    to_id = record_group.id
                    to_collection = CollectionNames.RECORD_GROUPS.value

                    for permission in permissions:
                        from_id = None
                        from_collection = None

                        if permission.entity_type == EntityType.USER:
                            resolved = await self._account_principal(
                                tx_store, record_group.connector_id, permission.external_id
                            )
                            if not resolved and permission.email:
                                resolved = await self._resolve_principal(
                                    permission.email, tx_store,
                                    account=(record_group.connector_id, permission.external_id),
                                )

                            if resolved:
                                from_id, from_collection = resolved
                            else:
                                self.logger.warning(f"Could not resolve a principal for a permission of record group {record_group.id}.")

                        elif permission.entity_type == EntityType.GROUP:
                            user_group = None
                            if permission.external_id:
                                user_group = await tx_store.get_user_group_by_external_id(
                                    connector_id=record_group.connector_id,
                                    external_id=permission.external_id,
                                    raise_on_error=True,
                                )

                            if user_group:
                                from_id = user_group.id
                                from_collection = CollectionNames.GROUPS.value
                            else:
                                self.logger.warning(f"Could not find a group for a permission of record group {record_group.id}.")

                        elif permission.entity_type == EntityType.ROLE:
                            user_role = None
                            if permission.external_id:
                                user_role = await tx_store.get_app_role_by_external_id(
                                    connector_id=record_group.connector_id,
                                    external_id=permission.external_id,
                                    raise_on_error=True,
                                )

                            if user_role:
                                from_id = user_role.id
                                from_collection = CollectionNames.ROLES.value
                            else:
                                self.logger.warning(f"Could not find role with external_id {permission.external_id} for RecordGroup permission.")
                        # (The ORG case is no longer needed here as it's handled by BELONGS_TO)
                        # Update adding ORG permission to allow fetching of records via record groups
                        elif permission.entity_type == EntityType.ORG:
                            from_id = self.org_id
                            from_collection = CollectionNames.ORGS.value

                        if from_id and from_collection:
                            record_group_permissions.append(
                                permission.to_arango_permission(from_id, from_collection, to_id, to_collection)
                            )

                    # Batch create (upsert) all permission edges for this record group
                    if record_group_permissions:
                        self.logger.debug(f"Creating/updating {len(record_group_permissions)} PERMISSION edges for RecordGroup {record_group.id}")
                    await self._write_permission_edges(
                        tx_store, to_id, to_collection, record_group_permissions,
                        replace=existing_record_group is not None,
                    )

                for record_group, old_group_name in moved_groups:
                    # The storage move is best-effort; it must not roll back the group writes.
                    try:
                        new_prefix = await storage_cleanup.build_record_group_hierarchical_prefix(
                            record_group.id,
                            record_group.connector_id,
                            transaction=tx_store.txn,
                        )
                        old_prefix = old_prefix_snapshot.get(record_group.external_group_id)
                        if old_prefix is None:
                            old_prefix = await storage_cleanup.build_record_group_hierarchical_prefix(
                                record_group.id,
                                record_group.connector_id,
                                override_leaf_name=old_group_name,
                                transaction=tx_store.txn,
                            )
                    except Exception as e:
                        self.logger.warning(
                            "Could not compute the storage prefixes of moved group %s; its content is not moved: %s",
                            record_group.id, e,
                        )
                        continue
                    if old_prefix and new_prefix and old_prefix != new_prefix:
                        owners = await self._group_move_owner(
                            storage_cleanup, record_group.id, transaction=tx_store.txn,
                        )
                        pending_moves.extend((self.org_id, old_prefix, new_prefix, owner) for owner in owners)

            progress = current_sync_progress(getattr(record_groups[0][0], "connector_id", None))
            if progress is not None:
                progress.note_containers(rg.external_group_id or rg.id for rg, _ in record_groups)
            await self._access_changed(rewritten)
            await self._flush_pending_blob_moves(pending_moves)

        except Exception as e:
            self._log_failure(f"Transaction on_new_record_groups failed: {str(e)}", e)
            raise e

    @retry_on_deadlock()
    async def update_record_group_name(self, folder_id: str, new_name: str, old_name: str = None, connector_id: str = None) -> None:
        """Update the name of an existing record group in the database.

        Renaming the group moves every blob beneath it via a prefix-based
        tree move.  For nested groups the full ancestor chain is resolved
        via ``get_record_group_path`` so the prefix includes parent groups
        (e.g. ``records/<cid>/<parent>/<old_name>``).  Both prefixes are
        computed AFTER the graph upsert: the new prefix uses the graph
        directly, the old prefix overrides the leaf name with the
        pre-rename value.
        """
        old_prefix: str | None = None
        new_prefix: str | None = None
        group_owners: list[tuple[str, ...]] = []
        old_group_name: str | None = None
        try:
            async with self.data_store_provider.transaction() as tx_store:
                existing_group = await tx_store.get_record_group_by_external_id(
                    connector_id=connector_id,
                    external_id=folder_id
                )

                if not existing_group:
                    self.logger.warning(
                        f"Cannot rename record group: Group with external ID {folder_id} not found in database"
                    )
                    return

                # Captured BEFORE existing_group.name is overwritten below --
                # the caller-supplied old_name parameter can be None, so this
                # is the only reliable source for the pre-rename name.
                old_group_name = existing_group.name

                # Trust an explicitly supplied connector_id first (it's the
                # caller's own connector context for this event); only fall
                # back to existing_group.connector_id -- a required RecordGroup
                # field, so always reliable -- when the caller omitted it.
                group_connector_id = connector_id or getattr(existing_group, "connector_id", None)

                storage_cleanup = self._get_storage_cleanup()
                if not group_connector_id:
                    self.logger.debug(
                        "Skipping blob relocation for record group %s: no connector_id available",
                        folder_id,
                    )

                existing_group.name = new_name
                existing_group.updated_at = get_epoch_timestamp_in_ms()

                await tx_store.batch_upsert_record_groups([existing_group])

                if storage_cleanup and group_connector_id:
                    new_prefix = await storage_cleanup.build_record_group_hierarchical_prefix(
                        existing_group.id,
                        group_connector_id,
                        transaction=tx_store.txn,
                    )
                    old_prefix = await storage_cleanup.build_record_group_hierarchical_prefix(
                        existing_group.id,
                        group_connector_id,
                        override_leaf_name=old_group_name,
                        transaction=tx_store.txn,
                    )
                    group_owners = await self._group_move_owner(
                        storage_cleanup, existing_group.id, transaction=tx_store.txn,
                    )

                self.logger.debug(
                    f"Successfully renamed record group {folder_id} from '{old_group_name}' to '{new_name}' "
                    f"(internal_id: {existing_group.id})"
                )

        except Exception as e:
            self._log_failure(f"Failed to update record group name for {folder_id}: {e}", e, exc_info=True)
            raise

        # Best-effort, post-commit -- same posture as every other move-tree
        # call site: a failure here is logged and not retried, leaving graph
        # and blob storage diverged until the next rename/move touches this
        # group or one of its records.
        if new_prefix and old_prefix and old_prefix != new_prefix:
            await self._flush_pending_blob_moves(
                [(self.org_id, old_prefix, new_prefix, owner) for owner in group_owners]
            )

    @retry_on_deadlock()
    async def inheritance_when_unreadable(
        self, collection: str, stored_id: str | None, *, raise_on_error: bool = False, written_back: bool = True
    ) -> bool:
        """Whether a stored node has an inherit edge. A new node, or one that has none, does not.

        ``inherit_permissions`` is not stored on the record. A value loaded back
        from the graph is the model default, so a failed read must look at the edge.
        The inheritance written back is then the stored one, which no write of it confirms
        (``access_kept_unread``). ``written_back=False`` when the answer is only looked at, not saved on the node.
        A failed read of the edge counts as "does not", or raises with ``raise_on_error``.
        """
        if not stored_id:
            return False
        if written_back:
            for connector_id in getattr(self, "_full_sync_runs", None) or ():
                self._note_full_sync_seen(connector_id, INHERITANCE_KEPT, stored_id)
        async with self.data_store_provider.transaction() as tx_store:
            edges = await tx_store.get_edges_from_node(
                f"{collection}/{stored_id}", CollectionNames.INHERIT_PERMISSIONS.value, raise_on_error=raise_on_error
            )
        return bool(edges)

    async def on_new_app_users(self, users: list[AppUser]) -> None:
        _note_people_phase()
        try:
            if not users:
                self.logger.warning("on_new_app_users received an empty list; skipping processing.")
                return
            users = [u for u in users if not await self.skips_permission_writes(u.connector_id)]
            if not users:
                return
            directory = users[0].app_name not in NOT_SOURCE_ACCOUNTS
            graph = await self._account_graph(users[0].connector_id) if directory else None

            async def link() -> None:
                # In the order of the addresses, as every connector does it: two that link the same people wait for each other instead of
                # each holding somebody the other needs next (a deadlock). A link only adds, so a stop in between leaves people unlinked
                # until the next sync, never one linked wrongly. The accounts go last and together: two of them with one address have to
                # be judged in one step.
                people = sorted(users, key=lambda u: u.email.lower())
                for start in range(0, len(people), _PEOPLE_PER_TRANSACTION):
                    await self._link_people(people[start:start + _PEOPLE_PER_TRANSACTION])
                if graph:
                    await self._link_people(users, graph)

            if not directory:
                await link()
            elif not await self.source_accounts(users[0].connector_id).before_link(users, write=link):
                # Raised, not returned: a caller taking the call as done would move its checkpoint past these users.
                raise RuntimeError(
                    f"the stored users of connector {users[0].connector_id} could not be read; nobody is linked")
            if graph:
                await self._access_changed([users[0].connector_id])

        except Exception as e:
            self._log_failure(f"Transaction on_new_users failed: {str(e)}", e)
            raise e

    @retry_on_deadlock()
    async def _link_people(self, users: list[AppUser], accounts: SourceAccountGraph | None = None) -> None:
        """One transaction of ``on_new_app_users``, with tries of its own: another connector that links the same people can be met in
        every part, and tries counted for the whole list ran out."""
        async with self.data_store_provider.transaction() as tx_store:
            if accounts:
                await accounts.upsert(tx_store, users)
            else:
                await tx_store.batch_upsert_app_users(users, self.org_id)

    async def withdraw_reported_unusable(self, connector_id: str, source_ids: set[str]) -> None:
        """Withdraw the stored links of the accounts the source reported unusable (disabled, suspended, invited) on the
        rows it returned. That is stated, not inferred from absence, so it holds when the listing was cut short too. A
        failure is logged and tried again next sync, as it must not stop the rewrites that follow."""
        if not source_ids:
            return
        try:
            gone = [u for u in await self.get_app_user_links(connector_id) if u.source_user_id in source_ids]
            if gone:
                await self.withdraw_app_user_access(connector_id, gone)
        except Exception as e:
            log_skipped_part(self.logger, e, f"Withdrawing accounts connector {connector_id} reported unusable failed; tried again "
                              f"next sync: {e}")

    @retry_on_deadlock()
    async def withdraw_app_user_access(
        self, connector_id: str, users: list[AppUser], *, drop_grants: bool = False,
    ) -> bool:
        """Remove the user-app relation of stored app users (``get_all_app_users``, so each id is
        the user's node). Without it no grant of the connector reaches the user, unless the gate is
        passed another way (the org's All team), so ``drop_grants`` also removes the user's own grants
        on the connector's records, record groups, user groups and roles in the same transaction.
        The connector then writes them again for a user it lists again. False when the permission write gate
        (``skips_permission_writes``) left everything as stored, so a caller does not report the users as withdrawn."""
        if await self.skips_permission_writes(connector_id):
            return False
        if users and getattr(users[0], "app_name", None) not in NOT_SOURCE_ACCOUNTS:
            await self.source_accounts(connector_id).note_withdrawn(users)
        graph = await self._account_graph(connector_id)
        # the SourceAccount writer reads and writes the connector's accounts under the lock the user listing holds
        lock = self.source_accounts(connector_id).lock if graph else contextlib.nullcontext()
        async with lock, self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            for user_id in {u.id for u in users if u.id}:
                # Grants first: where each statement commits alone (Neo4j without explicit transactions), a
                # failure in between leaves a linked user short of grants until the retry, never grants
                # without the withdrawal that should have taken them.
                if drop_grants:
                    await tx_store.remove_user_access_to_connector(connector_id, user_id)
                await tx_store.delete_edge(
                    user_id, CollectionNames.USERS.value,
                    connector_id, CollectionNames.APPS.value,
                    CollectionNames.USER_APP_RELATION.value,
                )
            if graph:
                await graph.withdraw(tx_store, users)
        self.logger.info(f"Withdrew connector {connector_id} from {len(users)} user(s) no longer eligible at the source")
        return True

    @retry_on_deadlock()
    async def link_authenticator_to_source_user(
        self,
        connector_id: str,
        created_by: str | None,
        email: str | None,
        source_user_id: str | None,
        app_name: Connectors | None,
        *,
        presence: Presence,
        listing: SourceUserListing | None = None,
    ) -> AuthenticatorLinkResult:
        """Keep the link from the user who authenticated this connector to the source account it
        is authenticated as. ``presence`` is what this sync's user listing proves about that user
        (``SourceUserListing.presence``). Given ``listing``, the presence is read from it for the
        authenticator this call resolves, so the decision and the write are about the same user.

        A user the listing shows (PRESENT) has their own account there, and the account the
        credentials act as belongs to someone else: they are recorded in the listed-authenticators
        marker, before their link is removed, and never linked again. Any other user the marker does
        not hold is linked, ABSENT or UNKNOWN alike: they hold the credentials, so the source already
        shows them what the account sees, and without the link they would see none of it here. When
        the account is the authenticator's own (same email) any link goes. A marker that cannot be
        read blocks making a link, never removing one. A link for this connector held by someone other
        than the current authenticator (it was authenticated again by another user, or by one who no
        longer exists) is removed on any Presence; a failed read of that user changes nothing.
        An account the connector's source-account graph holds is linked as that account, whatever the
        address says: signing the connector in as it shows the user holds it, also where two accounts
        share the address. Instances written before ``authenticatedBy`` existed fall back to the creator."""
        if await self.skips_permission_writes(connector_id):
            return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED)
        marker: list[str] = []
        marker_read = True
        try:
            marker = await read_listed_authenticators(self.config_service, connector_id)
        except Exception as e:
            self.logger.warning(
                f"Connector {connector_id}: could not read the listed-authenticators marker; "
                f"no link is made this sync, a link the source shows should go is still removed: {e}"
            )
            marker_read = False

        async def record_listed(authenticator_key: str) -> None:
            # Its own key, created if absent: recorded also when the marker could not be read, and never
            # overwriting what another writer recorded meanwhile.
            await add_listed_authenticator(self.config_service, self.logger, connector_id, authenticator_key)

        graph = (
            await self._account_graph(connector_id)
            if app_name is not None and app_name not in NOT_SOURCE_ACCOUNTS else None
        )
        lock = self.source_accounts(connector_id).lock if graph else contextlib.nullcontext()
        async with lock, self.data_store_provider.transaction() as tx_store:
            result = await self._decide_authenticator_link(
                tx_store, connector_id, created_by, email, source_user_id, app_name,
                presence=presence, listing=listing, marker=marker, may_create=marker_read,
                record_listed=record_listed, graph=graph,
            )

        changed = result.account_written or result.outcome is not AuthenticatorLink.UNCHANGED
        try:
            if result.linked_key and await self._listed_since(connector_id, result.linked_key):
                changed = True      # also when the removal fails: what is above has committed, and the link may be gone
                async with self.data_store_provider.transaction() as tx_store:
                    removed = await tx_store.remove_authenticated_as(connector_id)
                result = AuthenticatorLinkResult(
                    AuthenticatorLink.UNLINKED if removed or result.outcome is AuthenticatorLink.LINKED
                    else AuthenticatorLink.UNCHANGED
                )
        finally:
            if changed:
                # Same drop a finished sync does, for the same reason: this connector's cached
                # per-user record maps were built under the old link, so until they go a search
                # misses the source account's records — or keeps serving them once it is gone.
                await notify_connector_sync_completed(connector_id, self.org_id)
        return result

    async def _listed_since(self, connector_id: str, authenticator_key: str) -> bool:
        """Whether the marker holds the user a link was just written for. The decision read the marker before
        its transaction, and a sync of the same connector on another replica may have recorded them listed (and
        removed the link) in between; it records before it removes, so a link committed before this read is
        either seen here or removed by that sync. Unreadable counts as held: it blocks a link, as before."""
        try:
            return authenticator_key in await read_listed_authenticators(self.config_service, connector_id)
        except Exception as e:
            self.logger.warning(
                "Connector %s: could not check the listed-authenticators marker again after linking; "
                "the link is removed until a sync can read it: %s", connector_id, type(e).__name__,
            )
            return True

    async def _decide_authenticator_link(
        self,
        tx_store: TransactionStore,
        connector_id: str,
        created_by: str | None,
        email: str | None,
        source_user_id: str | None,
        app_name: Connectors | None,
        *,
        presence: Presence,
        listing: SourceUserListing | None = None,
        marker: list[str],
        may_create: bool,
        record_listed: "Callable[[str], Awaitable[None]] | None",
        graph: SourceAccountGraph | None = None,
    ) -> AuthenticatorLinkResult:
        """Apply the link decision inside the open transaction."""
        unchanged = AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED)
        authenticated_by, authenticator = await self._authenticator(tx_store, connector_id, created_by, org_id=self.org_id)
        authenticator_key = authenticator.get("_key") or authenticator.get("id")
        if not authenticator_key:
            self.logger.warning(f"User {authenticated_by} not found; connector {connector_id} has nobody to link")
            if not authenticated_by:
                return unchanged
            # Read, and there is no such user: the credentials are nobody's here, so a link left for the
            # connector belongs to whoever authenticated it before. A failed read raised above.
            removed = await tx_store.remove_authenticated_as(connector_id)
            return AuthenticatorLinkResult(AuthenticatorLink.UNLINKED if removed else AuthenticatorLink.UNCHANGED)
        if listing is not None:
            # The authenticator the caller asked about may not be this one (an earlier read failed, or the
            # connector was authenticated again since): what the listing shows about this one decides.
            presence = listing.presence(authenticator.get("email"))

        async def authenticator_links() -> list[dict]:
            return await tx_store.get_edges_from_node(
                f"users/{authenticator_key}", CollectionNames.AUTHENTICATED_AS.value, raise_on_error=True,
            ) or []

        async def drop_another_users_link() -> AuthenticatorLinkResult:
            # A link for this connector that the authenticator does not hold is someone else's, left from
            # before the connector was authenticated again: their credentials no longer run it, so it goes
            # whatever the listing says, also on a sync that could read neither the account nor the marker.
            if any(link.get("connectorId") == connector_id for link in await authenticator_links()):
                return unchanged
            removed = await tx_store.remove_authenticated_as(connector_id)
            return AuthenticatorLinkResult(AuthenticatorLink.UNLINKED if removed else AuthenticatorLink.UNCHANGED)

        if presence is Presence.PRESENT or authenticator_key in marker:
            if presence is Presence.PRESENT and record_listed is not None and authenticator_key not in marker:
                await record_listed(authenticator_key)
            removed = await tx_store.remove_authenticated_as(connector_id)
            return AuthenticatorLinkResult(AuthenticatorLink.UNLINKED if removed else AuthenticatorLink.UNCHANGED)

        source_account = graph.node_id(source_user_id) if graph else None
        if source_account and email and may_create:
            # Signing the connector in as the account shows the user holds it, whatever the address says: linked even
            # where two accounts share the address and the directory links neither. One withdrawn when its address passed on
            # is back when it signs in under another one: no list may ever show it.
            stored = await graph.stored(tx_store, [source_account])
            write_account = not stored or (stored[0].get("state") == "withdrawn" and stored[0].get("email") != email.strip().lower())
            if write_account:
                await graph.upsert(tx_store, [AppUser(
                    app_name=app_name, connector_id=connector_id, source_user_id=source_user_id,
                    email=email, full_name=email, org_id=self.org_id,
                )], state="unlisted")
            already = any(
                link.get("connectorId") == connector_id and link.get("_to") == f"{ACCOUNTS}/{source_account}"
                for link in await authenticator_links()
            )
            await tx_store.upsert_authenticated_as(
                authenticator_key, source_account, connector_id, self.org_id, target_collection=ACCOUNTS,
            )
            if already:
                return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED, linked_key=authenticator_key, account_written=write_account)
            self.logger.info(f"Connector {connector_id}: user {authenticated_by} authenticated as source account {source_account}")
            return AuthenticatorLinkResult(
                AuthenticatorLink.LINKED, authenticated_by, email, linked_key=authenticator_key, account_written=write_account)

        authenticator_email = (authenticator.get("email") or "").strip().lower()
        if email and authenticator_email == email.strip().lower():
            # The account is the authenticator's own, even when its id could not be read.
            removed = await tx_store.remove_authenticated_as(connector_id)
            return AuthenticatorLinkResult(AuthenticatorLink.UNLINKED if removed else AuthenticatorLink.UNCHANGED)

        if not email or not source_user_id:
            return await drop_another_users_link()

        if not may_create:
            return await drop_another_users_link()

        # A failed read raises: read as "no such user", it would create a second user for the address.
        source_user = await tx_store.get_user_by_email(email, org_id=self.org_id, raise_on_error=True)
        account = AppUser(
            app_name=app_name, connector_id=connector_id, source_user_id=source_user_id,
            email=email, full_name=email, org_id=self.org_id,
        )
        if source_user is None:
            # Same inactive stub + userAppRelation the user sync would create for this email
            await tx_store.batch_upsert_app_users([account], self.org_id)
            source_user = await tx_store.get_user_by_email(email, org_id=self.org_id)
        elif not await self._has_app_relation(tx_store, source_user.id, connector_id):
            # The account's user exists (another connector authenticated as it made it), but not as this
            # connector's: without the relation no grant of this connector reaches it, so the link shows
            # the authenticator nothing. For an existing user the upsert writes only that relation; one
            # already there is left alone, so its sync state is not reset.
            await tx_store.batch_upsert_app_users([account], self.org_id)
        if source_user is None:
            # The caller logs this text, so it names no address.
            raise RuntimeError(f"Could not create the source user for connector {connector_id}")

        already = any(
            link.get("connectorId") == connector_id and link.get("_to") == f"users/{source_user.id}"
            for link in await authenticator_links()
        )
        await tx_store.upsert_authenticated_as(authenticator_key, source_user.id, connector_id, self.org_id)
        if already:
            return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED, linked_key=authenticator_key)
        self.logger.info(f"Connector {connector_id}: user {authenticated_by} linked to source user {source_user.id}")
        return AuthenticatorLinkResult(AuthenticatorLink.LINKED, authenticated_by, email, linked_key=authenticator_key)

    @staticmethod
    async def _has_app_relation(tx_store: TransactionStore, user_id: str, connector_id: str) -> bool:
        # A failed read raises: read as "none", it would rewrite a relation that exists.
        relations = await tx_store.get_edges_from_node(
            f"{CollectionNames.USERS.value}/{user_id}", CollectionNames.USER_APP_RELATION.value, raise_on_error=True,
        ) or []
        return any(r.get("_to") == f"{CollectionNames.APPS.value}/{connector_id}" for r in relations)

    @staticmethod
    async def _authenticator(
        tx_store: TransactionStore, connector_id: str, created_by: str | None, *, org_id: str | None
    ) -> tuple[str | None, dict]:
        """The id and user document of whoever authenticated this connector: the app's
        ``authenticatedBy``, else (instances written before it existed) the creator, read in ``org_id``."""
        from app.edition_config import user_lookup_scope

        # A failed read raises: read as "nobody", it would let a grant or a link stand unchecked.
        app = await tx_store.get_app_by_id(connector_id, raise_on_error=True)
        authenticated_by = (app.authenticated_by if app else None) or created_by
        user = (
            await tx_store.get_user_by_user_id(authenticated_by, raise_on_error=True, **user_lookup_scope(org_id))
            if authenticated_by else None
        )
        return authenticated_by, user or {}

    async def get_linked_source_user_id(self, connector_id: str, created_by: str | None) -> str | None:
        """The source account id of the account this connector's authenticator link points at: the ``sourceUserId`` of
        the SourceAccount node when the link is to one (source accounts on), else of the linked user's user-app relation.
        None when there is no link, the account carries no id, or the node is not this org's account of this connector.
        A failed read raises: a caller decides from it whether the credentials moved."""
        async with self.data_store_provider.transaction() as tx_store:
            _, authenticator = await self._authenticator(tx_store, connector_id, created_by, org_id=self.org_id)
            key = authenticator.get("_key") or authenticator.get("id")
            if not key:
                return None
            # The authenticator link only: with source accounts on, the user may also hold directory links to accounts
            # that carry their address (``via: directory``).
            links = [e for e in await tx_store.get_edges_from_node(
                f"{CollectionNames.USERS.value}/{key}", CollectionNames.AUTHENTICATED_AS.value, raise_on_error=True,
            ) if e.get("connectorId") == connector_id and (e.get("via") or AUTHENTICATOR) == AUTHENTICATOR]
            if not links:
                return None
            collection, slash, target = str(links[0].get("_to") or "").partition("/")
            if not slash:
                collection, target = CollectionNames.USERS.value, collection
            if collection == ACCOUNTS:
                source_user_id = await self._linked_account_source_id(tx_store, connector_id, target)
            else:
                relation = await tx_store.get_edge(
                    target, CollectionNames.USERS.value, connector_id, CollectionNames.APPS.value,
                    CollectionNames.USER_APP_RELATION.value, raise_on_error=True,
                ) if target else None
                source_user_id = (relation or {}).get("sourceUserId")
        return str(source_user_id) if source_user_id not in (None, "") else None

    async def _linked_account_source_id(self, tx_store: "TransactionStore", connector_id: str, node: str) -> str | None:
        """The ``sourceUserId`` of SourceAccount ``node``, only when it is this org's account of ``connector_id``: its
        connector matches and its key is the one this org and connector derive for that id (``account_node_id``)."""
        if not node or not self.org_id:
            return None
        for account in await SourceAccountGraph.stored(tx_store, [node]):
            # The derived key is the org binding: account_node_id hashes this org into it, so no other org's account has this key.
            sid = account.get("sourceUserId")
            if ((account.get("_key") or account.get("id")) == node and account.get("connectorId") == connector_id and sid
                    and account_node_id(self.org_id, connector_id, str(sid)) == node):
                return str(sid)
        return None

    async def get_app_authenticator_user(self, connector_id: str, created_by: str | None) -> dict:
        """The user document of whoever authenticated this connector; empty when there is none."""
        async with self.data_store_provider.transaction() as tx_store:
            _, user = await self._authenticator(tx_store, connector_id, created_by, org_id=self.org_id)
        return user

    @retry_on_deadlock()
    async def unlink_authenticator(self, connector_id: str) -> None:
        """Remove the link from the user who authenticated this connector to a source account,
        for a connector whose credentials no longer name one (a bot token, say)."""
        if await self.skips_permission_writes(connector_id):
            return
        async with self.data_store_provider.transaction() as tx_store:
            link_changed = await tx_store.remove_authenticated_as(connector_id)
        if link_changed:
            # As in link_authenticator_to_source_user: cached record maps were built under the link
            await notify_connector_sync_completed(connector_id, self.org_id)

    @retry_on_deadlock()
    async def on_external_app_users(self, emails: list[str], connector_id: str) -> None:
        """
        Give external collaborators a flagged membership edge on an app.

        An external collaborator holds a grant on individual records but is not a member
        of the app, so browse — which walks down from the app — cannot reach them. The
        flagged edge is what makes the app visible and marks the principal as one whose
        records need hoisting to app level.

        Principals are resolved, never created: a caller supplies emails it has already
        seen on permissions, so _handle_record_permissions (or on_new_user_groups, for
        group members) has created any Person that should exist. Resolution therefore
        runs with create_if_missing=False — an email nothing else has already written a
        Person or User for has no grant behind it, and gets no edge instead of a Person
        this method would have to originate and the reaper would just delete next run.

        Membership creation is create-only, so a collaborator who is also a real app user
        keeps their unflagged edge.
        """
        if not emails or await self.skips_permission_writes(connector_id):
            return

        try:
            async with self._sync_transaction() as tx_store:
                for email in emails:
                    resolved = await self._resolve_principal(email, tx_store, create_if_missing=False)
                    if not resolved:
                        self.logger.debug("No principal for an external address; skipping app membership")
                        continue

                    principal_id, principal_collection = resolved
                    await tx_store.ensure_app_membership(
                        principal_id,
                        principal_collection,
                        connector_id,
                        is_external=True,
                    )

            self.logger.info(
                "Ensured external app membership for %d collaborator(s) on connector %s",
                len(emails),
                connector_id,
            )
        except Exception as e:
            self._log_failure(f"Transaction on_external_app_users failed: {str(e)}", e)
            raise e

    @retry_on_deadlock()
    async def reap_external_app_users(self, connector_id: str) -> int:
        """
        Drop external membership for collaborators whose shares no longer exist.

        The counterpart to on_external_app_users: that grants membership when a share
        appears, this withdraws it once every share behind it is gone. Without it the
        membership edge outlives its justification and the collaborator keeps seeing an
        app with nothing in it.

        Connectors call this at the end of a sync, once every permission the run touched
        is committed - judging an edge against half-written permissions would reap
        someone whose share is merely still being processed.

        It is cleanup: a race lost to concurrent writers on the last attempt reaps nothing and returns 0 with one
        warning, so the sync that called it carries on, and the next sync reaps. Any other failure raises.
        """
        if await self.skips_permission_writes(connector_id):
            return 0
        try:
            async with self.data_store_provider.transaction() as tx_store:
                reaped = await tx_store.reap_stale_external_app_relations(connector_id)
            if reaped:
                await self._access_changed([connector_id])
                self.logger.info(
                    "Removed %d orphaned person node(s) while reaping connector %s",
                    reaped,
                    connector_id,
                )
            return reaped
        except Exception as e:
            if is_retryable(self, e) and not will_retry(self, e):
                self.logger.warning("External app users of connector %s not reaped: lost to concurrent writers (%s); the next sync reaps them",
                                    connector_id, type(e).__name__)
                return 0
            self._log_failure(f"Transaction reap_external_app_users failed: {str(e)}", e)
            raise e

    @retry_on_deadlock()
    async def on_new_user_groups(
        self,
        user_groups: list[tuple[AppUserGroup, list[AppUser]]],
        *,
        replace_members: bool = True,
    ) -> None:
        """
        Processes new user groups, upserts them, and creates permission edges.
        This follows the logic of 'on_new_record_groups'.

        ``replace_members=False`` only adds the given members and keeps the existing ones,
        for callers that can see just part of a group's membership at a time.

        Each group is written in a transaction of its own. A group's replace locks every one of
        its members, and groups share members: two syncs that each wrote several groups in one
        transaction took those locks group by group, in different orders, and deadlocked. A
        replace is idempotent, so a group written before a failure is just written again when
        the call is retried.
        """
        rewritten: set[str] = set()
        _note_people_phase()
        try:
            if not user_groups:
                self.logger.warning("on_new_user_groups received an empty list; skipping processing.")
                return
            user_groups = [(g, m) for g, m in user_groups if not await self.skips_permission_writes(g.connector_id)]
            if not user_groups:
                return

            try:
                skipped = await self._write_user_groups_apart(user_groups, rewritten, replace_members=replace_members)
            finally:
                # The groups written before an error stay committed, so their access lists
                # must drop whatever happens to the rest.
                await self._access_changed(rewritten)
            if skipped:
                raise GraphMemoryLimitError(
                    f"{len(skipped)} of {len(user_groups)} user groups were not written because the graph "
                    "server's transaction memory pool refused their member list (the others are written and "
                    f"not retried): {', '.join(skipped[:20])}. Raise NEO4J_MEMORY_LIMIT (the transaction memory is derived from it) or, if you pinned them, NEO4J_HEAP_MAX, NEO4J_dbms_memory_transaction_total_max or NEO4J_db_memory_transaction_max",
                    operation="group replace",
                    groups=skipped,
                )

        except Exception as e:
            self._log_failure(f"Transaction on_new_user_groups failed: {str(e)}", e)
            raise e

    async def _write_user_groups_apart(
        self,
        user_groups: list[tuple[AppUserGroup, list[AppUser]]],
        rewritten: set[str],
        *,
        replace_members: bool,
    ) -> list[str]:
        """Write each group in a transaction of its own. A group the memory pool refuses is skipped
        and named in the result; the others commit, and the connectors of those that replaced existing
        members are added to *rewritten*."""
        skipped: list[str] = []
        for user_group, members in user_groups:
            refused = False
            try:
                async with self._sync_transaction() as tx_store:
                    if await self._write_user_group(tx_store, user_group, members, replace_members=replace_members):
                        rewritten.add(user_group.connector_id)
            except GraphMemoryLimitError:
                refused = True
            # Any other error, the pool's own unmarked one included, propagates: a group under the bulk
            # size is refused for want of room a neighbour holds, which the caller's bounded retry outlasts.
            if refused:
                # Its transaction rolled back whole, so its previous members stand.
                skipped.append(user_group.source_user_group_id or user_group.id)
        return skipped

    async def _write_user_group(
        self,
        tx_store: TransactionStore,
        user_group: AppUserGroup,
        members: list[AppUser],
        *,
        replace_members: bool,
    ) -> bool:
        """Upsert one user group and write its member edges in *tx_store*. True when the group existed
        before, so its members were rewritten."""
        # Set the org_id on the object, as it's needed for the doc
        user_group.org_id = self.org_id

        self.logger.debug(f"Processing user group: {user_group.name} with id {user_group.id}")

        # Check if the user group already exists in the DB
        # Raising: None below means "create", with the fresh id already
        # on the object, so a lookup that failed would write a second
        # group for the same external id -- and split its members and
        # permission edges across the two. Pseudo-groups for users
        # without an email come through here too.
        existing_user_group = await tx_store.get_user_group_by_external_id(
            connector_id=user_group.connector_id,
            external_id=user_group.source_user_group_id,
            raise_on_error=True,
        )

        if existing_user_group is None:
            # The ID is already set by default_factory, but we log
            self.logger.debug(f"Creating new user group with id: {user_group.id}")
        else:
            # Overwrite the new UUID with the existing one
            user_group.id = existing_user_group.id
            self.logger.debug(f"Updating existing user group with id: {user_group.id}")
            user_group.updated_at = get_epoch_timestamp_in_ms()

        # 1. Upsert the user group document
        # (This uses batch_upsert_user_groups and the to_arango... method)
        await tx_store.batch_upsert_user_groups([user_group])


        user_group_permissions = []
        # Set the 'to' side of the edge to be this user group
        to_id = user_group.id
        to_collection = CollectionNames.GROUPS.value

        accounts = [await self._account_principal(tx_store, user_group.connector_id, m.source_user_id) for m in members]
        # One read for all members looked up by address: the transaction remembers each, and the lookups below find them there.
        by_address = [m.email for m, account in zip(members, accounts, strict=True) if m.email and not account]
        await tx_store.get_users_by_emails(by_address, raise_on_error=True, org_id=self.org_id)
        for member, account in zip(members, accounts, strict=True):
            resolved = account
            if not resolved and member.email:
                resolved = await self._resolve_principal(
                    member.email.lower(), tx_store, account=(user_group.connector_id, member.source_user_id)
                )

            if not resolved:
                self.logger.warning(f"Could not resolve a principal for a member of user group {user_group.id}.")
                continue

            permission = Permission(
                external_id=member.id,
                email=member.email,
                type=PermissionType.READ,
                entity_type=EntityType.USER
            )
            from_id, from_collection = resolved

            user_group_permissions.append(
                permission.to_arango_permission(from_id, from_collection, to_id, to_collection)
            )

        # Batch create (upsert) all permission edges for this user group
        if user_group_permissions:
            self.logger.debug(f"Creating/updating {len(user_group_permissions)} PERMISSION edges for UserGroup {user_group.id}")
        await self._write_permission_edges(
            tx_store, to_id, to_collection, user_group_permissions,
            replace=replace_members and existing_user_group is not None,
        )
        self._note_full_sync_seen(user_group.connector_id, CollectionNames.GROUPS.value, user_group.id)
        if replace_members or existing_user_group is None:
            self._note_access_read(user_group.connector_id, CollectionNames.GROUPS.value, user_group.id)
        return existing_user_group is not None

    @retry_on_deadlock()
    async def on_new_app_roles(self, roles: list[tuple[AppRole, list[AppUser]]]) -> None:
        """
        Processes new app roles, upserts them, and creates permission edges
        from users to these roles.
        """
        rewritten: set[str] = set()
        _note_people_phase()
        try:
            if not roles:
                self.logger.warning("on_new_app_roles received an empty list; skipping processing.")
                return
            roles = [(r, m) for r, m in roles if not await self.skips_permission_writes(r.connector_id)]
            if not roles:
                return

            async with self._sync_transaction() as tx_store:
                for role, members in roles:
                    # Set the org_id on the object, as it's needed for the doc
                    role.org_id = self.org_id

                    self.logger.debug(f"Processing app role: {role.name}")

                    # Check if the app role already exists in the DB
                    # Raising, for the same reason as user groups above: a failed
                    # lookup would otherwise create a second role for one external id.
                    existing_app_role = await tx_store.get_app_role_by_external_id(
                        connector_id=role.connector_id,
                        external_id=role.source_role_id,
                        raise_on_error=True,
                    )

                    if existing_app_role is None:
                        # The ID is already set by default_factory, but we log
                        self.logger.debug(f"Creating new app role with id: {role.id}")
                    else:
                        # Overwrite the new UUID with the existing one
                        role.id = existing_app_role.id
                        self.logger.debug(f"Updating existing app role with id: {role.id}")
                        role.updated_at = get_epoch_timestamp_in_ms()

                    # 1. Upsert the app role document
                    await tx_store.batch_upsert_app_roles([role])


                    role_permissions = []
                    # Set the 'to' side of the edge to be this role
                    to_id = role.id
                    to_collection = CollectionNames.ROLES.value

                    for member in members:
                        account = await self._account_principal(tx_store, role.connector_id, member.source_user_id)
                        if account:
                            role_permissions.append(Permission(
                                external_id=member.id, email=member.email, type=PermissionType.READ, entity_type=EntityType.USER,
                            ).to_arango_permission(*account, to_id, to_collection))
                            continue
                        user = None
                        if member.email:
                            # Find the user's internal DB ID. A read that fails is raised:
                            # answered as "no such user", the rewrite below dropped the member.
                            user = await tx_store.get_user_by_email(member.email, raise_on_error=True, org_id=self.org_id)
                            if user and not await self._holds_address(
                                role.connector_id, member.email, member.source_user_id, user.id
                            ):
                                continue

                        if not user:
                            self.logger.warning(f"Could not find a user for a member of app role {role.id}.")
                            continue

                        permission = Permission(
                            external_id=member.id,
                            email=member.email,
                            type=PermissionType.READ,
                            entity_type=EntityType.USER
                        )
                        from_id = user.id
                        from_collection = CollectionNames.USERS.value

                        role_permissions.append(
                            permission.to_arango_permission(from_id, from_collection, to_id, to_collection)
                        )

                    # Batch create (upsert) all permission edges for this role
                    if role_permissions:
                        self.logger.debug(f"Creating/updating {len(role_permissions)} PERMISSION edges for AppRole {role.id}")
                    await self._write_permission_edges(
                        tx_store, to_id, to_collection, role_permissions,
                        replace=existing_app_role is not None,
                    )
                    self._note_full_sync_seen(role.connector_id, CollectionNames.ROLES.value, role.id)
                    self._note_access_read(role.connector_id, CollectionNames.ROLES.value, role.id)
                    if existing_app_role is not None:
                        rewritten.add(role.connector_id)

            await self._access_changed(rewritten)

        except Exception as e:
            self._log_failure(f"Transaction on_new_app_roles failed: {str(e)}", e)
            raise e

    async def on_new_app(self, app: App) -> None:
        pass

    async def on_new_app_group(self, app_group: AppGroup) -> None:
        pass



    async def get_all_active_users(self, *, raise_on_error: bool = False) -> list[User]:
        """``raise_on_error`` raises a failed read instead of answering ``[]``."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_users(self.org_id, active=True, raise_on_error=raise_on_error)

    async def get_all_users(self, *, raise_on_error: bool = False) -> list[User]:
        """Every user of the org, active or not. ``raise_on_error`` raises a failed read instead of answering ``[]``."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_users(self.org_id, active=False, raise_on_error=raise_on_error)

    async def get_user_by_user_id(
        self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None
    ) -> User | None:
        scope = {} if org_id is None else {"org_id": org_id}
        async with self.data_store_provider.transaction() as tx_store:
            raw = await tx_store.get_user_by_user_id(user_id, raise_on_error=raise_on_error, **scope)
        if not raw:
            return None
        return User.from_arango_user(raw) if isinstance(raw, dict) else raw

    async def get_users_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False
    ) -> list[User]:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_users_with_permission_to_node(
                node_id, node_collection, raise_on_error=raise_on_error
            )

    async def get_groups_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False
    ) -> list[AppUserGroup]:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_groups_with_permission_to_node(
                node_id, node_collection, raise_on_error=raise_on_error
            )

    async def org_has_permission_to_node(self, node_id: str, node_collection: str) -> bool:
        """Whether a grant to this processor's whole organisation is stored on the node. A failed read raises."""
        async with self.data_store_provider.transaction() as tx_store:
            edges = await tx_store.get_edges_to_node(
                f"{node_collection}/{node_id}", CollectionNames.PERMISSION.value, raise_on_error=True
            )
        # Each graph store names an edge's source in its own way, as in ``has_stored_permissions``.
        return any(
            (edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id')}")
            == f"{CollectionNames.ORGS.value}/{self.org_id}"
            for edge in edges
        )

    async def get_roles_on_record(self, record_id: str) -> tuple[dict[str, str], dict[str, str]]:
        """The role of each permission edge into a record from a person (by lowercased email: a user, the source account
        a grant is written on where the connector keeps its accounts in the graph, or a Person an external collaborator is
        stored as; the highest role when several) and from a group (by its id at the source). A withdrawn account holds
        nothing.
        Read with the user, group, node and edge lookups every store has; a failed read raises."""
        async with self.data_store_provider.transaction() as tx_store:
            users = await tx_store.get_users_with_permission_to_node(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
            groups = await tx_store.get_groups_with_permission_to_node(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
            edges = await tx_store.get_edges_to_node(
                f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.PERMISSION.value, raise_on_error=True
            )
            ends = []
            for edge in edges:
                # ArangoDB answers `_from`; Neo4j and PostgreSQL answer from_collection and from_id.
                collection, _, key = str(edge.get("_from") or "").partition("/")
                if edge.get("from_collection"):
                    collection, key = edge["from_collection"], edge.get("from_id")
                ends.append((collection, key, read_role(edge.get("role")) or PermissionType.READ.value))
            person_keys = sorted({k for c, k, _ in ends if c == CollectionNames.PEOPLE.value and k})
            people = await tx_store.get_nodes_by_field_in(
                CollectionNames.PEOPLE.value, "_key", person_keys, ["_key", "email"], raise_on_error=True
            ) if person_keys else []
        # The store's lookup answers users and live source accounts alike.
        members = {u.id: u.email.lower() for u in users if u.email}
        names = {
            CollectionNames.USERS.value: members,
            ACCOUNTS: members,
            CollectionNames.PEOPLE.value: {p["_key"]: p["email"].lower() for p in people if p.get("_key") and p.get("email")},
            CollectionNames.GROUPS.value: {g.id: g.source_user_group_id for g in groups if g.source_user_group_id},
        }
        persons: dict[str, str] = {}
        group_roles: dict[str, str] = {}
        for collection, key, role in ends:
            name = names.get(collection, {}).get(key)
            if name is None:
                continue
            if collection == CollectionNames.GROUPS.value:
                group_roles[name] = role
            elif PERMISSION_HIERARCHY.get(role, 0) > PERMISSION_HIERARCHY.get(persons.get(name, ""), 0):
                persons[name] = role
        return persons, group_roles

    async def delete_principal_permission_from_record(self, record_id: str, email: str, connector_id: str) -> None:
        """Delete the permission edges into a record of the user, of the connector's source accounts and of the Person (an
        external collaborator) with an email. A failed read raises, so nothing is left unremoved. When only the
        source-account setting cannot be read, the user's and the Person's go first (``SourceAccountModeUnread``)."""
        if await self.skips_permission_writes(connector_id):
            return
        async with self._removal_transaction() as tx_store:
            user = await tx_store.get_user_by_email(email, raise_on_error=True, org_id=self.org_id)
            person = await tx_store.get_person_by_email(email, self.org_id, raise_on_error=True)
            graph, unread = await self._account_graph_for_removal(connector_id)
            holders = [
                (principal.id, collection)
                for principal, collection in ((user, CollectionNames.USERS.value), (person, CollectionNames.PEOPLE.value))
                if principal is not None
            ] + [(key, ACCOUNTS) for key in (await graph.holding(tx_store, email) if graph else [])]
            edges = [
                {"from_id": key, "from_collection": collection, "to_id": record_id,
                 "to_collection": CollectionNames.RECORDS.value}
                for key, collection in holders
            ]
            deleted = await tx_store.batch_delete_edges(edges, collection=CollectionNames.PERMISSION.value) if edges else 0
        if deleted:
            await self._access_changed([connector_id])
        if unread:
            raise unread

    @retry_on_deadlock()
    async def drop_withdrawn_grants(self, record_id: str, connector_id: str, drops: Callable[[str], bool]) -> None:
        """Delete the grants on a record held by the connector's withdrawn source accounts whose lowercased address
        ``drops`` names. They open nothing, so ``get_roles_on_record`` leaves them out, but they would again once the
        account is listed. A live account with the same address keeps its own. Nothing to do where the connector keeps no
        accounts in the graph. A failed read raises."""
        if await self.skips_permission_writes(connector_id):
            return
        graph, unread = await self._account_graph_for_removal(connector_id)
        if unread:
            raise unread
        if graph is None:
            return
        async with self._removal_transaction() as tx_store:
            held = [key for collection, key in await self._grant_holders(tx_store, record_id) if collection == ACCOUNTS]
            edges = [
                _grant_edge(ACCOUNTS, account.get("_key") or account.get("id"), record_id)
                for account in (await graph.stored(tx_store, held) if held else [])
                if account.get("state") == "withdrawn" and drops((account.get("email") or "").lower())
            ]
            if edges:
                await tx_store.batch_delete_edges(edges, collection=CollectionNames.PERMISSION.value)

    # Same reach as the user lookups (get_users_with_permission_to_node walks 8 inherit hops).
    GROUP_ACCESS_MAX_HOPS = 8

    async def get_groups_with_access_to_record(self, record: Record) -> list[AppUserGroup]:
        """Groups granted on a record, the records above it and its record groups, nearest first.

        For a connector that has to act as some user to fetch a record's bytes and
        finds no user grant: a group grant only names the group, whose members the
        connector expands from its source. ``get_groups_with_permission_to_node``
        reads one node, so this climbs the hierarchy the grants are inherited along.
        """
        groups: list[AppUserGroup] = []
        seen: set[str] = set()

        async def collect(node_id: str, collection: str) -> None:
            for group in await self.get_groups_with_permission_to_node(node_id, collection):
                if group.id not in seen:
                    seen.add(group.id)
                    groups.append(group)

        node: Record | None = record
        for _ in range(self.GROUP_ACCESS_MAX_HOPS + 1):
            await collect(node.id, CollectionNames.RECORDS.value)
            parent = node.parent_external_record_id
            next_node = await self.get_record_by_external_id(record.connector_id, parent) if parent else None
            if next_node is None:
                break
            node = next_node

        external_group_id = node.external_record_group_id
        for _ in range(self.GROUP_ACCESS_MAX_HOPS + 1):
            if not external_group_id:
                break
            record_group = await self.get_record_group_by_external_id(record.connector_id, external_group_id)
            if record_group is None:
                break
            await collect(record_group.id, CollectionNames.RECORD_GROUPS.value)
            external_group_id = record_group.parent_external_group_id
        return groups

    async def get_user_by_source_id(
        self, source_user_id: str, connector_id: str, *, raise_on_error: bool = False
    ) -> User | None:
        """``raise_on_error`` raises a failed read instead of answering None."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_user_by_source_id(
                source_user_id, connector_id, raise_on_error=raise_on_error
            )

    async def get_user_by_email(self, email: str, *, raise_on_error: bool = False) -> User | None:
        """``raise_on_error`` raises a failed read instead of answering None."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_user_by_email(email, raise_on_error=raise_on_error, org_id=self.org_id)

    async def get_user_group_by_external_id(
        self, connector_id: str, external_id: str, *, raise_on_error: bool = False
    ) -> AppUserGroup | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_user_group_by_external_id(
                connector_id, external_id, raise_on_error=raise_on_error
            )

    async def get_app_user_by_email(self, email: str, connector_id: str) -> AppUser | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_app_user_by_email(email, connector_id)

    async def get_all_app_users(
        self, connector_id: str, *, raise_on_error: bool = False
    ) -> list[AppUser]:
        """``raise_on_error`` raises a failed read instead of answering ``[]``."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_app_users(
                self.org_id, connector_id, raise_on_error=raise_on_error
            )

    async def get_app_user_links(self, connector_id: str) -> list[SimpleNamespace]:
        """The users of this org linked to the connector with a source user id, guests
        included, as ``id`` / ``source_user_id`` / ``email`` items for ``withdraw_app_user_access``.
        A failed read raises."""
        async with self.data_store_provider.transaction() as tx_store:
            links = await tx_store.get_app_user_links(self.org_id, connector_id)
        return [SimpleNamespace(id=link["id"], source_user_id=link["sourceUserId"], email=link.get("email")) for link in links]

    async def get_all_user_groups(self, connector_id: str, *, raise_on_error: bool = False) -> list[AppUserGroup]:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_user_groups(connector_id, self.org_id, raise_on_error=raise_on_error)

    @retry_on_deadlock()
    async def batch_upsert_user_groups(self, user_groups: list[AppUserGroup]) -> None:
        """Write user groups without their members, one node per external id.

        A group arrives with a fresh id and is written by id, so each one that
        is already stored takes that node's id, as in ``on_new_user_groups``;
        otherwise every sync would add a copy of the group, and its members and
        the permissions naming it would be split across the copies.
        """
        user_groups = [ug for ug in user_groups if not await self.skips_permission_writes(ug.connector_id)]
        for ug in user_groups:
            ug.org_id = self.org_id
        if not user_groups:
            return
        async with self.data_store_provider.transaction() as tx_store:
            ids: dict[tuple[str, str], str] = {}
            for ug in user_groups:
                key = (ug.connector_id, ug.source_user_group_id)
                if key not in ids:
                    # Raising, as in on_new_user_groups: a failed lookup taken
                    # for "not stored" would write the copy this prevents.
                    existing = await tx_store.get_user_group_by_external_id(
                        connector_id=ug.connector_id,
                        external_id=ug.source_user_group_id,
                        raise_on_error=True,
                    )
                    ids[key] = existing.id if existing is not None else ug.id
                ug.id = ids[key]
            await tx_store.batch_upsert_user_groups(user_groups)

        # A full sync gives each of these groups its members once it has run to
        # the end, by external id (finish_full_sync_memberships), even if none
        # came; left unseen, the unlink would also take the grants that name it.
        for ug in user_groups:
            self._note_full_sync_seen(ug.connector_id, GROUP_WRITTEN_WITHOUT_MEMBERS, ug.source_user_group_id)

    @retry_on_deadlock()
    async def delete_edges_between_collections(
        self,
        from_id: str,
        from_collection: str,
        edge_collection: str,
        to_collection: str,
        connector_id: str | None = None,
    ) -> None:
        """``connector_id`` names the connector whose access the deleted edges granted."""
        if await self.skips_permission_writes(connector_id):
            return
        async with self.data_store_provider.transaction() as tx_store:
            await tx_store.delete_edges_between_collections(
                from_id, from_collection, edge_collection, to_collection
            )
        await self._access_changed([connector_id])

    async def get_records_by_file_path(self, connector_id: str, path: str) -> list[Record]:
        """Records of a connector whose file node stores exactly ``path``, trashed or not."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_records_by_file_path(connector_id, path)

    async def record_in_group(self, record_id: str, record_group_id: str) -> bool:
        """Whether the record is filed in the record group (a BELONGS_TO edge). A failed read raises."""
        async with self.data_store_provider.transaction() as tx_store:
            edges = await tx_store.get_edges_from_node(
                f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.BELONGS_TO.value, raise_on_error=True
            )
        return any(record_group_id_from_edge(edge) == record_group_id for edge in edges or [])

    async def get_users_on_record_group(self, record_group_id: str) -> set[str]:
        """The lowercased email of each user the record group grants directly. A failed read raises."""
        async with self.data_store_provider.transaction() as tx_store:
            users = await tx_store.get_users_with_permission_to_node(
                record_group_id, CollectionNames.RECORD_GROUPS.value, raise_on_error=True
            )
        return {u.email.lower() for u in users if u.email}

    async def get_record_groups_of_type(self, connector_id: str, group_type: RecordGroupType) -> list[dict]:
        """The connector's record groups of a type, as externalGroupId, groupName and description. A failed read
        raises."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_nodes_by_filters(
                CollectionNames.RECORD_GROUPS.value,
                {"connectorId": connector_id, "groupType": group_type.value},
                ["externalGroupId", "groupName", "description"], raise_on_error=True,
            ) or []

    async def get_record_group_by_external_id(
        self, connector_id: str, external_id: str
    ) -> RecordGroup | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_record_group_by_external_id(
                connector_id=connector_id, external_id=external_id
            )

    @retry_on_deadlock()
    async def upsert_permission_edge(
        self,
        from_id: str,
        from_collection: str,
        to_id: str,
        to_collection: str,
        permission: Permission,
        upgrade_only: bool = False,
        *,
        connector_id: str,
    ) -> dict | None:
        """Atomically create or replace a permission edge. Returns the old edge if one existed.

        When *upgrade_only* is True the existing permission is kept whenever its
        hierarchy level is equal to or higher than the requested one (i.e. never
        downgrade).  When False (default) the edge is replaced on any difference.

        ``connector_id`` is the connector the grant comes from; while it is unlicensed nothing is
        written (``skips_permission_writes``) and None is returned.
        """
        if await self.skips_permission_writes(connector_id):
            return None
        async with self.data_store_provider.transaction() as tx_store:
            existing_edge = await tx_store.get_edge(
                from_id=from_id,
                from_collection=from_collection,
                to_id=to_id,
                to_collection=to_collection,
                collection=CollectionNames.PERMISSION.value,
            )
            if existing_edge:
                existing_role = existing_edge.get("role")
                new_role = permission.type.value
                if existing_role == new_role:
                    return existing_edge
                if upgrade_only:
                    existing_level = PERMISSION_HIERARCHY.get(existing_role, 0)
                    new_level = PERMISSION_HIERARCHY.get(new_role, 0)
                    if existing_level >= new_level:
                        return existing_edge
            # No delete first: the upsert below overwrites the edge in place, and on
            # Neo4j a delete committed on its own, so a failed create lost the grant.
            edge_data = permission.to_arango_permission(
                from_id=from_id,
                from_collection=from_collection,
                to_id=to_id,
                to_collection=to_collection,
            )
            await tx_store.batch_create_edges(
                [edge_data], collection=CollectionNames.PERMISSION.value
            )
            return existing_edge

    async def get_record_by_external_id(
        self, connector_id: str, external_record_id: str, *, raise_on_error: bool = False,
    ) -> Record | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_record_by_external_id(
                connector_id=connector_id, external_id=external_record_id, raise_on_error=raise_on_error,
            )

    async def get_records_by_external_ids(
        self, connector_id: str, external_record_ids: list[str], visibility: RecordVisibility = RecordVisibility.ALL,
    ) -> dict[str, Record]:
        """``get_record_by_external_id`` for many ids in one read: ``{external id: Record}`` for those that exist."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_records_by_external_ids(connector_id, list(external_record_ids), visibility)

    async def get_typed_record_by_external_id(
        self, connector_id: str, external_record_id: str, *, raise_on_error: bool = False,
    ) -> Record | None:
        """Like ``get_record_by_external_id``, but as its subclass (WebpageRecord, FileRecord, ...).

        The external-id lookup returns a base Record, which cannot be queued for indexing.
        ``raise_on_error`` propagates a failed read instead of answering None, for a caller
        that would otherwise take None for "nothing stored".
        """
        record = await self.get_record_by_external_id(connector_id, external_record_id, raise_on_error=raise_on_error)
        graph = getattr(self.data_store_provider, "graph_provider", None)
        if record is None or graph is None:
            return record
        if raise_on_error:
            return await graph.get_record_by_id(record.id, raise_on_error=True)
        return await graph.get_record_by_id(record.id)

    async def get_slack_message_records_in_span(
        self, connector_id: str, external_group_id: str, start_ms: int, end_ms: int,
    ) -> list[Record]:
        """The live message records of a Slack channel or thread group whose span lies
        inside ``[start_ms, end_ms]``. Raises when they cannot be read: the caller
        deletes the ones a later read of Slack no longer holds."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_slack_message_records_in_span(
                connector_id, external_group_id, start_ms, end_ms,
            )

    async def get_records_by_parent(
        self,
        connector_id: str,
        parent_external_record_id: str,
        record_type: str | None = None,
        *,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        """Return all child records whose parent_external_record_id matches.

        Used to check whether a folder record is empty before deleting it, and to
        find the records to link under a parent again. Every store matches on the
        child's stored ``externalParentId``, not on ``PARENT_CHILD`` edges, so it
        also finds children whose edges a full sync removed. Live children only by
        default, so a folder whose children are all in the trash reads as empty; a
        walk that collects what a delete must remove passes ``RecordVisibility.ALL``.
        """
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_records_by_parent(
                connector_id=connector_id,
                parent_external_record_id=parent_external_record_id,
                record_type=record_type,
                visibility=visibility,
            )

    async def get_records_by_record_type(
        self,
        connector_id: str,
        record_type: RecordType | str,
    ) -> list[Record]:
        """Return this connector's records of ``record_type``."""
        type_value = (record_type.value if isinstance(record_type, RecordType) else record_type)
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_records_by_record_type(
                connector_id=connector_id,
                record_type=type_value,
            )

    async def get_records_in_record_group(
        self,
        connector_id: str,
        external_group_id: str,
        limit: int,
        after_key: str | None = None,
        *,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        """Return up to ``limit`` of this connector's records in one record group, ordered by id.

        For the next page, pass the last returned record's id as ``after_key``.
        """
        async with self.data_store_provider.transaction() as tx_store:
            group = await tx_store.get_record_group_by_external_id(
                connector_id=connector_id, external_id=external_group_id
            )
            if not group:
                return []
            return await tx_store.get_records_by_status(
                org_id=self.org_id,
                connector_id=connector_id,
                status_filters=None,
                record_group_id=group.id,
                limit=limit,
                after_key=after_key,
                visibility=visibility,
            )

    async def get_records_by_status(
        self,
        connector_id: str,
        status_filters: list[str] | None,
        limit: int | None = None,
        record_group_id: str | None = None,
        is_placeholder: bool | None = None,
        after_key: str | None = None,
        exclude_statuses: list[str] | None = None,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        """Get records by indexing status, scoped to the current org.

        Mirrors ``tx_store.get_records_by_status`` — see there for parameter
        semantics (pagination, placeholder/record-group scoping, etc).
        """
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_records_by_status(
                org_id=self.org_id,
                connector_id=connector_id,
                status_filters=status_filters,
                limit=limit,
                record_group_id=record_group_id,
                is_placeholder=is_placeholder,
                after_key=after_key,
                exclude_statuses=exclude_statuses,
                visibility=visibility,
            )

    async def get_placeholder_records(
        self,
        connector_id: str,
        record_group_id: str | None = None,
    ) -> list[Record]:
        """Return unreconciled placeholder (stub) records for a connector.

        Used by a connector's post-sync sweep to backfill ancestors that were
        never synced (e.g. filtered out of scope). Pass ``record_group_id`` to
        scope the sweep to a single record group.
        """
        return await self.get_records_by_status(
            connector_id,
            status_filters=None,
            record_group_id=record_group_id,
            is_placeholder=True,
        )

    async def get_app_by_id(self, connector_id: str) -> AppMetadata | None:
        """
        Get app metadata (scope, createdBy, etc.) from the database.

        Args:
            connector_id: The connector/app ID

        Returns:
            AppMetadata object or None if not found
        """
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_app_by_id(connector_id)

    @retry_on_deadlock()
    async def on_user_group_member_removed(
        self,
        external_group_id: str,
        user_email: str,
        connector_id: str
    ) -> bool:
        """
        Remove a user from a user group.

        Returns:
            bool: True if the membership was removed. False if there was nothing to
            remove: the user or the group is not stored, or the user was not a member.

        Raises:
            Exception: if a lookup or the delete fails. The user is then still in the
            group and keeps its access, so the caller must try the removal again.
        """
        if await self.skips_permission_writes(connector_id):
            return False
        async with self.data_store_provider.transaction() as tx_store:
            # A user or group that could not be read is not one that is not there:
            # returning False on a failed read would leave the user in the group.
            user = await tx_store.get_user_by_email(user_email, raise_on_error=True, org_id=self.org_id)
            # With the connector's accounts in the graph, the membership may sit on the account that holds the address.
            graph = await self._account_graph(connector_id)
            members = [(user.id, CollectionNames.USERS.value)] if user else []
            members += [(k, ACCOUNTS) for k in (await graph.holding(tx_store, user_email) if graph else [])]
            if not members:
                self.logger.warning(
                    f"Cannot remove member from group {external_group_id}: "
                    "no user has the member's address"
                )
                return False

            user_group = await tx_store.get_user_group_by_external_id(
                connector_id=connector_id,
                external_id=external_group_id,
                raise_on_error=True,
            )
            if not user_group:
                self.logger.warning(
                    f"Cannot remove member from group: "
                    f"Group with external ID {external_group_id} not found in database"
                )
                return False

            # Not delete_edge: ArangoDB's answers False when the delete fails, the
            # same answer as "was not a member".
            deleted = await tx_store.batch_delete_edges(
                [{"from_id": key, "from_collection": coll, "to_id": user_group.id, "to_collection": CollectionNames.GROUPS.value}
                 for key, coll in members],
                collection=CollectionNames.PERMISSION.value,
            )

        if deleted:
            await self._access_changed([connector_id])
            person = getattr(user, "user_id", None)
            await notify_principals_changed(self.org_id or None, user_ids=[person] if person else [])
            self.logger.debug(
                f"Successfully removed user {person} from group {user_group.name} "
                f"(external_id: {external_group_id})"
            )
            return True

        self.logger.warning(
            f"No permission edge found between user {getattr(user, 'id', None)} "
            f"and group {user_group.name} (external_id: {external_group_id})"
        )
        return False

    @retry_on_deadlock()
    async def on_user_group_member_added(
        self,
        external_group_id: str,
        user_email: str,
        permission_type: PermissionType,
        connector_id: str,
        source_user_id: str | None = None,
    ) -> bool:
        """``source_user_id`` is the source account the event names: at a re-used address only the account holding it now
        is added, never an earlier one."""
        if await self.skips_permission_writes(connector_id):
            return False
        people: list[str] = []
        try:
            # a webhook event outside any sync: nothing else moves the viewer-scope version for this grant
            async with self._drop_access_after({connector_id}), self._people_changed_after(people), grant_fence().shared(), \
                    self.data_store_provider.transaction() as tx_store:
                # 1. The member: the SourceAccount the event names when the connector keeps its accounts in the graph,
                # as the bulk write (_write_user_group) does, else the user with this address.
                account = await self._account_principal(tx_store, connector_id, source_user_id)
                user = await tx_store.get_user_by_email(user_email, org_id=self.org_id)
                if account is None:
                    if not user:
                        self.logger.warning(
                            f"Cannot add member to group {external_group_id}: "
                            "no user has the member's address"
                        )
                        return False
                    if not await self._holds_address(connector_id, user_email, source_user_id, user.id):
                        return False
                from_id, from_collection = account or (user.id, CollectionNames.USERS.value)

                # 2. Look up the user group by external ID
                user_group = await tx_store.get_user_group_by_external_id(
                    connector_id=connector_id,
                    external_id=external_group_id
                )
                if not user_group:
                    self.logger.warning(
                        f"Cannot add member to group: "
                        f"Group with external ID {external_group_id} not found in database"
                    )
                    return False

                # 3. Check if permission edge already exists
                existing_edge = await tx_store.get_edge(
                    from_id=from_id,
                    from_collection=from_collection,
                    to_id=user_group.id,
                    to_collection=CollectionNames.GROUPS.value,
                    collection=CollectionNames.PERMISSION.value
                )
                if existing_edge:
                    self.logger.debug(f"Permission edge already exists between user {getattr(user, 'id', None)} and group {user_group.name}")
                    return False

                # 4. Create the permission object (external_id is not used when storing in arango).
                # A membership is the user's grant on the group, typed USER like the ones
                # on_new_user_groups writes: access queries follow only USER edges into a group.
                permission = Permission(
                    external_id=from_id,
                    email=user_email,
                    type=permission_type,
                    entity_type=EntityType.USER
                )

                # 5. Create new permission edge since it doesn't exist
                permission_edge = permission.to_arango_permission(
                    from_id=from_id,
                    from_collection=from_collection,
                    to_id=user_group.id,
                    to_collection=CollectionNames.GROUPS.value
                )

                await tx_store.batch_create_edges(
                    [permission_edge],
                    collection=CollectionNames.PERMISSION.value
                )
                if user is not None and getattr(user, "user_id", None):
                    people.append(user.user_id)

                self.logger.debug(
                    f"Successfully added user {getattr(user, 'id', None)} to group {user_group.name} "
                    f"(external_id: {external_group_id}) with permission {permission_type}"
                )
                return True

        except Exception as e:
            if self._must_propagate(e, None):
                raise
            self.logger.error(
                f"Failed to add a user to group {external_group_id}: {error_text(e)}",
                exc_info=True
            )
            return False

    @retry_on_deadlock()
    async def create_user_group_membership(
        self,
        user_source_id: str,
        group_external_id: str,
        connector_id: str,
    ) -> bool:
        """Add one member to a user group. Only ever adds.

        During a full sync the membership is also noted, so that once the sync
        has run to the end the group's members can be replaced, in one write,
        by exactly those it read (finish_full_sync_memberships). Deleting the old
        members ahead of the list would take access away from everyone not yet
        re-added if the sync stopped part-way.
        """
        if await self.skips_permission_writes(connector_id):
            return False
        tracking = self._full_sync_run(connector_id) is not None
        try:
            async with self._sync_transaction() as tx_store:
                created = await tx_store.create_user_group_membership(
                    user_source_id, group_external_id, connector_id
                )
                if not tracking:
                    return created
                user = await tx_store.get_user_by_source_id(user_source_id, connector_id) if created else None
                if created and user is not None:
                    self._note_full_sync_seen(
                        connector_id,
                        GROUP_MEMBERSHIP,
                        (group_external_id, user.id, user_source_id, user.email),
                    )
                else:
                    self._note_full_sync_seen(connector_id, GROUP_MEMBERS_UNSURE, group_external_id)
                return created
        except Exception as e:
            if self._must_propagate(e, None):
                raise
            if tracking:
                self._note_full_sync_seen(connector_id, GROUP_MEMBERS_UNSURE, group_external_id)
            self.logger.error(
                f"Failed to create user group membership "
                f"({user_source_id} -> {group_external_id}): {e}",
                exc_info=True,
            )
            return False

    async def finish_full_sync_memberships(self, connector_id: str, run: FullSyncSeen) -> None:
        """After a full sync ran to the end, give each group that gained members
        one at a time exactly the members this sync read for it.

        Every group written without members this sync is covered, including one
        that got none (a department with no users): its members become the empty
        list. One replace per group, of the member edges into it only, from the
        complete list, so a member removed at the source goes, the grants that
        name the group stay, and nobody is ever left without access part-way.
        Every group node with that connector and external id is handled, not
        one: syncs before #4126 wrote a new copy of the group each time, and the
        grants and memberships naming it may sit on any copy. Each copy gets the
        same members and counts as seen, so none of them is unlinked with its
        grants. A group one of whose membership writes did not land has no
        complete list to replace with: the members stored on every copy are
        added to each copy instead, so whichever copy a grant was rewritten onto
        this sync, nobody who had access through any copy loses it. A group
        node that on_new_user_groups already rewrote is left as it is. Every group
        handled here counts as seen, so the unlink after this does not touch it.
        Raises on failure: the caller then owes another full sync. A sync that skipped
        a permission write while unlicensed, even if the licence came back since,
        replaces nothing: the members it skipped would lose their access.
        """
        if connector_id in self.__dict__.get("_permissions_skipped", ()) or await self.skips_permission_writes(connector_id):
            return
        groups = CollectionNames.GROUPS.value
        external_ids = (
            set(run.group_memberships) | run.groups_members_unsure | run.groups_written_without_members
        )
        if not external_ids:
            return
        for external_id in sorted(external_ids):
            members = run.group_memberships.get(external_id, {})
            async def give_members(
                tx_store: TransactionStore, external_id: str, members: dict[str, tuple[str, str]]
            ) -> tuple[list[str], list[str], list[str]]:
                copies = await tx_store.get_nodes_by_filters(
                    groups,
                    {"connectorId": connector_id, "externalGroupId": external_id},
                    raise_on_error=True,
                )
                group_ids = sorted({doc.get("_key") or doc.get("id") for doc in copies or []} - {None})
                pending = [group_id for group_id in group_ids if not run.has(groups, group_id)]
                if external_id in run.groups_members_unsure:
                    await self._give_every_copy_all_stored_members(tx_store, group_ids, pending)
                    pending = []
                # Recorded earlier in the sync: an address that changed hands since keeps no membership of its earlier
                # account (the change of hands already removed it), so each member is judged again now.
                accounts = self.source_accounts(connector_id)
                await accounts.ensure_loaded([email for _, email in members.values() if email])
                members = {user_id: (sid, email) for user_id, (sid, email) in members.items()
                           if not email or accounts.admits(email, sid)}
                changed: set[str] = set()
                for group_id in pending:
                    # Whoever joins or leaves: what they may open changes with the group.
                    changed |= await self._group_member_keys(tx_store, group_id) ^ set(members)
                    edges = [
                        Permission(
                            external_id=source_id,
                            email=email,
                            type=PermissionType.READ,
                            entity_type=EntityType.USER,
                        ).to_arango_permission(user_id, CollectionNames.USERS.value, group_id, groups)
                        for user_id, (source_id, email) in members.items()
                    ]
                    await tx_store.replace_edges_to(group_id, groups, edges, CollectionNames.PERMISSION.value)
                return group_ids, pending, await self._member_user_ids(tx_store, changed)

            async with grant_fence().shared():      # judged and written with no change of hands in between
                group_ids, rewritten, people = await self.data_store_provider.execute_in_transaction(
                    give_members, external_id, members)
            for group_id in group_ids:
                run.add(groups, group_id)
            for group_id in rewritten:
                run.add(ACCESS_READ, (groups, group_id))
            if people:
                await notify_principals_changed(self.org_id or None, user_ids=people)
        await self._access_changed([connector_id])

    @staticmethod
    async def _give_every_copy_all_stored_members(
        tx_store: TransactionStore, group_ids: list[str], targets: list[str]
    ) -> None:
        """Add the members stored on any of *group_ids* to each of *targets*.

        Only adds: a member list this sync could not read in full is never a
        reason to take anyone out. A failed read raises, so the group is not
        marked seen and the sync owes another full sync instead.
        """
        groups = CollectionNames.GROUPS.value
        system_keys = {"_key", "_id", "_rev", "_from", "_to", "from_id", "from_collection", "to_id", "to_collection"}
        members: dict[tuple[str, str], dict] = {}
        for group_id in group_ids:
            # Raising: a read that failed taken for "no members" would leave the
            # copy holding a grant with nobody on it, then mark it seen.
            for edge in await tx_store.get_edges_to_node(
                f"{groups}/{group_id}", CollectionNames.PERMISSION.value, raise_on_error=True
            ) or []:
                if edge.get("_from"):
                    from_collection, _, from_id = edge["_from"].partition("/")
                else:
                    from_collection, from_id = edge.get("from_collection", ""), edge.get("from_id", "")
                if from_collection and from_id:
                    props = {k: v for k, v in edge.items() if k not in system_keys}
                    members.setdefault((from_collection, from_id), props)
        if not members:
            return
        for group_id in targets:
            await tx_store.batch_create_edges(
                [
                    {**props, "from_id": from_id, "from_collection": from_collection,
                     "to_id": group_id, "to_collection": groups}
                    for (from_collection, from_id), props in members.items()
                ],
                collection=CollectionNames.PERMISSION.value,
            )

    @retry_on_deadlock()
    async def update_user_group_name(
        self,
        external_group_id: str,
        new_name: str,
        connector_id: str,
    ) -> bool:
        if await self.skips_permission_writes(connector_id):
            return False
        try:
            async with self.data_store_provider.transaction() as tx_store:
                existing_group = await tx_store.get_user_group_by_external_id(
                    connector_id=connector_id,
                    external_id=external_group_id,
                )
                if not existing_group:
                    self.logger.warning(
                        f"Cannot rename user group: Group with external ID "
                        f"{external_group_id} not found in database"
                    )
                    return False

                existing_group.name = new_name
                existing_group.org_id = self.org_id
                existing_group.updated_at = get_epoch_timestamp_in_ms()
                await tx_store.batch_upsert_user_groups([existing_group])

                self.logger.debug(
                    f"Successfully renamed user group {external_group_id} to '{new_name}' "
                    f"(internal_id: {existing_group.id})"
                )
                return True

        except Exception as e:
            self._log_failure(
                f"Failed to rename user group {external_group_id}: {e}", e,
                exc_info=True,
            )
            raise

    @retry_on_deadlock()
    async def on_user_group_deleted(
        self,
        external_group_id: str,
        connector_id: str
    ) -> bool:
        """
        Delete a user group and all its associated edges from the database.

        Args:
            external_group_id: The external ID of the group from the source system
            connector_id: The ID of the connector (e.g., 'DROPBOX')

        Returns:
            bool: True once the group is gone, including when it was not stored.

        Raises:
            Exception: if the lookup or the delete fails. The group then still gives
            its members access, so the caller must try the deletion again.
        """
        if await self.skips_permission_writes(connector_id):
            return False
        async with self.data_store_provider.transaction() as tx_store:
            # Raising: a group that could not be read would otherwise be reported
            # as already deleted, and stay.
            user_group = await tx_store.get_user_group_by_external_id(
                connector_id=connector_id,
                external_id=external_group_id,
                raise_on_error=True,
            )

            if not user_group:
                self.logger.warning(
                    f"Group with external ID {external_group_id} not in database, skipping deletion"
                )
                return True

            group_internal_id = user_group.id
            group_name = user_group.name
            # Read before the edges go: each member loses what the group gave them.
            members = await self._member_user_ids(
                tx_store, await self._group_member_keys(tx_store, group_internal_id),
            )

            self.logger.debug(f"Deleting user group: {group_name} (internal_id: {group_internal_id})")

            await tx_store.delete_nodes_and_edges([group_internal_id], CollectionNames.GROUPS.value)

        await self._access_changed([connector_id])
        await notify_principals_changed(self.org_id or None, user_ids=members)
        self.logger.debug(
            f"Successfully deleted user group {group_name} "
            f"(external_id: {external_group_id}, internal_id: {group_internal_id}) "
            f"and all associated edges"
        )
        return True

    @retry_on_deadlock()
    async def delete_user_group_by_id(self, group_id: str) -> None:
        """
        Delete a user group by its internal ID, including all associated edges.

        Args:
            group_id: The internal ID of the user group to delete
        """
        members: list[str] = []
        try:
            async with self.data_store_provider.transaction() as tx_store:
                # Read before the edges go: each member loses what the group gave them.
                members = await self._member_user_ids(
                    tx_store, await self._group_member_keys(tx_store, group_id),
                )
                await tx_store.delete_user_group_by_id(group_id)
                self.logger.debug(f"Successfully deleted user group with ID: {group_id}")
        except Exception as e:
            self._log_failure(f"Failed to delete user group {group_id}: {str(e)}", e,exc_info=True)
            raise
        finally:
            # a group that held access is gone (or may be)
            await notify_principals_changed(self.org_id or None, user_ids=members)

    @retry_on_deadlock()
    async def migrate_group_permissions_to_user(
        self,
        group_id: str,
        user_email: str,
        connector_id: str,
        tx_store: TransactionStore | None = None
    ) -> bool:
        """
        Migrate all permissions from a group to a user.

        This is a generic method that can be used by any connector to transfer
        permissions from a group to a user. It handles:
        - Getting all permission edges from the group
        - Checking for existing user permissions (duplicates)
        - Upgrading permissions when needed (e.g., READER → WRITER)
        - Batch creating new permission edges

        Args:
            group_id: The internal ID of the group to migrate permissions from
            user_email: Email of the user to migrate permissions to
            connector_id: Connector ID for logging
            tx_store: Optional transaction store to participate in caller's transaction.
                     If not provided, a new transaction will be created.

        Returns:
            True when the group may go: every grant of it whose node exists is now the user's (or it had none).
            A grant is written only after its node, so one whose node is missing outlived a deletion: it opens
            nothing and goes with the group (a record in the trash still has its node, and one made again is
            written with the grants its source lists then). False when the user is not found in this org or a
            grant could not be moved, so the group must be kept.

        Raises when the grants, or which of their nodes exist, could not be read: nothing is moved then.
        """
        if await self.skips_permission_writes(connector_id):
            return False
        # If no transaction provided, create one and recursively call with it
        if tx_store is None:
            async with self.data_store_provider.transaction() as new_tx_store:
                return await self.migrate_group_permissions_to_user(
                    group_id, user_email, connector_id, new_tx_store
                )

        # Get the user object
        user = await tx_store.get_user_by_email(user_email, org_id=self.org_id)
        if not user:
            self.logger.warning(
                f"User of group {group_id} not found in users collection, "
                f"cannot migrate permissions. Skipping."
            )
            return False

        # Get all permission edges FROM the group
        group_node_id = f"{CollectionNames.GROUPS.value}/{group_id}"
        # raise_on_error: an unread list is not an empty one, and "nothing to move" lets the caller delete the group
        permission_edges = await tx_store.get_edges_from_node(
            from_node_id=group_node_id,
            edge_collection=CollectionNames.PERMISSION.value,
            raise_on_error=True,
        )

        if not permission_edges:
            self.logger.debug(f"No permissions found for group {group_id}")
            return True

        migrated_count = 0
        skipped_count = 0
        failed_count = 0
        new_permission_edges = []

        # Process each permission edge
        for edge in permission_edges:
            try:
                target_node_id = edge.get("_to")
                if not target_node_id:
                    continue

                # Extract target ID and collection from _to
                target_parts = target_node_id.split("/", 1)
                if len(target_parts) != ARANGO_NODE_ID_PARTS:
                    continue

                target_collection, target_id = target_parts

                # Get permission type from edge
                role_str = edge.get("role", "READER")
                try:
                    permission_type = PermissionType(role_str)
                except ValueError:
                    permission_type = PermissionType.READ  # Default fallback

                # Check if user already has permission to this target
                existing_edge = await tx_store.get_edge(
                    from_id=user.id,
                    from_collection=CollectionNames.USERS.value,
                    to_id=target_id,
                    to_collection=target_collection,
                    collection=CollectionNames.PERMISSION.value
                )

                if existing_edge:
                    # User already has permission, check if we need to upgrade it
                    existing_role = existing_edge.get("role", "READER")
                    existing_role_level = PERMISSION_HIERARCHY.get(existing_role, 0)
                    new_role_level = PERMISSION_HIERARCHY.get(permission_type.value, 0)

                    if new_role_level > existing_role_level:
                        # The batch upsert below overwrites the edge in place. A delete
                        # here committed on its own on Neo4j, so a failure before that
                        # batch left the user with no permission at all.
                        permission = Permission(
                            email=user_email,
                            type=permission_type,
                            entity_type=EntityType.USER
                        )
                        edge_data = permission.to_arango_permission(
                            from_id=user.id,
                            from_collection=CollectionNames.USERS.value,
                            to_id=target_id,
                            to_collection=target_collection
                        )
                        new_permission_edges.append(edge_data)
                        migrated_count += 1
                        self.logger.debug(
                            f"Upgraded permission for user {user.id} to {target_node_id} "
                            f"(from {existing_role} to {permission_type.value})"
                        )
                    else:
                        skipped_count += 1
                        self.logger.debug(
                            f"User {user.id} already has permission to {target_node_id} "
                            f"(existing: {existing_role}, group: {permission_type.value}), skipping"
                        )
                else:
                    # Create new permission edge for user (batch create later)
                    permission = Permission(
                        email=user_email,
                        type=permission_type,
                        entity_type=EntityType.USER
                    )

                    edge_data = permission.to_arango_permission(
                        from_id=user.id,
                        from_collection=CollectionNames.USERS.value,
                        to_id=target_id,
                        to_collection=target_collection
                    )

                    new_permission_edges.append(edge_data)
                    migrated_count += 1

            except Exception as e:
                self.logger.warning(
                    f"Failed to process permission edge {edge.get('_key', 'unknown')} "
                    f"for user {user.id}: {error_text(e)}",
                    exc_info=True
                )
                failed_count += 1
                continue

        # A grant can outlive its node on ArangoDB, which refuses to write one into a node that is gone, and the whole batch with it:
        # such a grant opens nothing, so it is left out and the others move. The nodes are read in the transaction that writes.
        targets: dict[str, list[str]] = {}
        for edge_data in new_permission_edges:
            targets.setdefault(edge_data["to_collection"], []).append(edge_data["to_id"])
        there = {collection: await tx_store.get_existing_keys(collection, keys) for collection, keys in targets.items()}
        new_permission_edges = [e for e in new_permission_edges if e["to_id"] in there[e["to_collection"]]]
        if gone := migrated_count - len(new_permission_edges):
            migrated_count -= gone
            self.logger.info("Permissions into missing nodes were not moved", extra={"group_id": group_id, "skipped_count": gone})

        # Batch create all new permission edges
        if new_permission_edges:
            await tx_store.batch_create_edges(
                new_permission_edges,
                collection=CollectionNames.PERMISSION.value
            )

        if migrated_count > 0 or skipped_count > 0:
            self.logger.debug(
                f"Permission migration complete for user {user.id}: "
                f"migrated {migrated_count}, skipped {skipped_count} duplicates"
            )
        return failed_count == 0

    @retry_on_deadlock()
    async def migrate_group_to_user_by_external_id(
        self,
        group_external_id: str,
        user_email: str,
        connector_id: str
    ) -> None:
        """
        Migrate permissions from a group to a user and delete the group.
        This is a convenience method that handles the entire flow atomically.

        This method:
        1. Finds the group by external ID
        2. Migrates all permissions from group to user (one into a node that is gone goes with the group)
        3. Deletes the group
        All in a single transaction.

        Args:
            group_external_id: External ID of the group to migrate from
            user_email: Email of the user to migrate permissions to
            connector_id: Connector ID
        """
        if await self.skips_permission_writes(connector_id):
            return
        async with self.data_store_provider.transaction() as tx_store:
            # Find the group by external ID
            group = await tx_store.get_user_group_by_external_id(
                connector_id=connector_id,
                external_id=group_external_id
            )

            if not group:
                self.logger.debug(
                    f"Group with external ID {group_external_id} not found for connector {connector_id}"
                )
                return

            self.logger.debug(
                f"Migrating group '{group.name}' ({group.id}) to its user"
            )

            # Migrate permissions (using the same transaction)
            if not await self.migrate_group_permissions_to_user(
                group_id=group.id,
                user_email=user_email,
                connector_id=connector_id,
                tx_store=tx_store
            ):
                # deleting the group now would drop grants nobody received; the next sync retries
                self.logger.warning(
                    f"Kept group {group.id}: its permissions were not all moved to the user"
                )
                return

            # Delete the group (this will also delete all its edges)
            await tx_store.delete_user_group_by_id(group.id)

        await self._access_changed([connector_id])
        self.logger.debug(f"Completed migration and deleted group '{group.name}'")

    @retry_on_deadlock()
    async def on_app_role_deleted(
        self,
        external_role_id: str,
        connector_id: str
    ) -> bool:
        """
        Delete an app role and all its associated edges from the database.

        Args:
            external_role_id: The external ID of the role from the source system
            connector_id: The instance ID of the connector

        Returns:
            bool: True if the role was deleted, False if it was not stored.

        Raises:
            Exception: if the lookup or the delete fails. The role then still gives
            its members access, so the caller must try the deletion again.
        """
        if await self.skips_permission_writes(connector_id):
            return False
        async with self.data_store_provider.transaction() as tx_store:
            # Raising: a role that could not be read is not a role that is not there.
            app_role = await tx_store.get_app_role_by_external_id(
                connector_id=connector_id,
                external_id=external_role_id,
                raise_on_error=True,
            )

            if not app_role:
                self.logger.warning(
                    f"Cannot delete role: Role with external ID {external_role_id} not found in database"
                )
                return False

            role_internal_id = app_role.id
            role_name = app_role.name

            self.logger.debug(f"Deleting app role: {role_name} (internal_id: {role_internal_id})")

            await tx_store.delete_nodes_and_edges([role_internal_id], CollectionNames.ROLES.value)

        await self._access_changed([connector_id])
        self.logger.debug(
            f"Successfully deleted app role {role_name} "
            f"(external_id: {external_role_id}, internal_id: {role_internal_id}) "
            f"and all associated edges"
        )
        return True

    # Roots per cascade call when a deleted group's records are removed, so a
    # large team folder does not become one enormous transaction.
    GROUP_DELETE_BATCH = 500

    @retry_on_deadlock()
    async def on_record_group_deleted(
        self,
        external_group_id: str,
        connector_id: str,
        *,
        trash_live_records: bool = False,
    ) -> bool:
        """Delete a record group gone at the source, with everything below it.

        Its child groups and every record in any of them go too, with their
        vectors: a record left behind would keep a ``recordGroupId`` to a node
        that no longer exists, with no hierarchy parent and no inheritance.

        With the trash on, those records go to the trash instead, and the
        groups are kept with their edges while a record in the trash still
        belongs to one of them, so a restore puts it back. The purge removes a
        group once its last such record goes. Keeping it counts as done and
        returns True. ``trash_live_records`` changes nothing here: the group's
        live records always go with it.

        Returns:
            bool: True if the group was found and deleted, False otherwise.
        """
        try:
            soft_delete = await is_soft_delete_enabled(self.config_service)
            async with self.data_store_provider.transaction() as tx_store:
                record_group = await tx_store.get_record_group_by_external_id(
                    connector_id=connector_id,
                    external_id=external_group_id
                )
                if not record_group:
                    self.logger.warning(
                        f"Cannot delete a record group of connector {connector_id}: it is not found."
                    )
                    return False
                group_ids, record_ids, shared = await self._collect_group_subtree(tx_store, record_group.id)
                # A record whose own group is elsewhere only leaves these groups.
                for record_id, (_, in_groups) in shared.items():
                    await self._drop_shared_groups(tx_store, record_id, in_groups)
            if shared:
                await self._access_changed([connector_id])
                await self._publish_membership_sync((vrid, connector_id) for vrid, _ in shared.values())

            self.logger.debug(
                f"Deleting record group '{record_group.name}' ({record_group.id}): "
                f"{len(group_ids)} group(s), {len(record_ids)} record(s)"
            )
            # Every record of the group is listed, so no batch walks into another
            # batch's subtree: a folder of the first would take its whole tree
            # into one transaction. A record in the trash goes too, or it would
            # outlive its group; with the trash on, the live ones join it there.
            for i in range(0, len(record_ids), self.GROUP_DELETE_BATCH):
                result = await self.on_records_deleted_cascade(
                    record_ids[i:i + self.GROUP_DELETE_BATCH], connector_id,
                    cascade_children=False, include_trashed_roots=True, soft_delete=soft_delete,
                )
                if not (result or {}).get("success", False):
                    raise RuntimeError(f"record delete failed: {(result or {}).get('reason')}")

            # A repository's code-graph build state is keyed by its group: left behind, the scheduled rebuild asks for it
            # again and again. Also with the trash on (a restore asks for a build again); the build runner forgets one a
            # running build writes back. Removed before the group, so a failure leaves the group for a retry of every step.
            async with self.data_store_provider.transaction() as tx_store:
                for group_id in group_ids:
                    await tx_store.delete_sync_point(code_build_state_key(group_id))

            if soft_delete and record_ids:
                self.logger.debug(
                    f"Keeping record group (external_id: {external_group_id}): records in the trash still belong to it"
                )
                # The mark tells the purge these groups are gone at the source, so each
                # goes once its last record does. The next upsert clears it.
                now = get_epoch_timestamp_in_ms()
                async with self.data_store_provider.transaction() as tx_store:
                    marked = await tx_store.batch_update_nodes(
                        [
                            {"id": group_id, "isDeletedAtSource": True, "deletedAtSourceTimestamp": now}
                            for group_id in group_ids
                        ],
                        CollectionNames.RECORD_GROUPS.value,
                    )
                if marked is False:
                    raise RuntimeError(f"Could not mark record group {record_group.id} for the purge")
            else:
                async with self.data_store_provider.transaction() as tx_store:
                    await tx_store.delete_nodes_and_edges(group_ids, CollectionNames.RECORD_GROUPS.value)
            # Each code file's delete kept its names for the group's next build, which never comes (trash on: a restored
            # file is present again, which such a point never serves).
            for group_id in group_ids:
                await deleted_files.forget_group(
                    getattr(self.data_store_provider, "graph_provider", None), self.org_id, group_id, self.logger,
                )
            # A connector's record delete leaves the access cache to the end of its
            # sync; a group taken away at the source drops it now.
            await self._access_changed([connector_id])
            return True

        except Exception as e:
            if self._must_propagate(e, None):
                raise
            self.logger.error(
                f"Failed to delete a record group of connector {connector_id}: {str(e)}",
                exc_info=True
            )
            return False

    @retry_on_deadlock()
    async def unlink_shared_records_except(
        self, connector_id: str, external_group_id: str, keep_external_ids: Iterable[str],
    ) -> int:
        """Take the records shared into a record group (a user's "Shared with Me") out of it, except ``keep_external_ids``:
        for a connector that has just read every item the group's user is shared at the source. A record whose own
        group this is stays. Its membership, inheritance and hierarchy edges to the group go, and a moved record's
        membership is published again. Reads raise, so a failed read removes nothing. Returns how many left. Runs while
        unlicensed too: it only narrows what the group reaches, and the full sync that lifts the limit does not prune
        these edges, so a share taken away meanwhile would otherwise outlive the limit."""
        keep = set(keep_external_ids)
        refreshes: list[tuple[str, str]] = []
        # explicit: on Neo4j each statement commits alone otherwise, and a membership
        # delete that landed without the other two hides the record from the retry.
        async with self.data_store_provider.transaction(explicit=True) as tx_store:
            group = await tx_store.get_record_group_by_external_id(
                connector_id=connector_id, external_id=external_group_id,
            )
            if not group:
                return 0
            for edge in await tx_store.get_edges_to_node(
                f"{CollectionNames.RECORD_GROUPS.value}/{group.id}", CollectionNames.BELONGS_TO.value,
                raise_on_error=True,
            ) or []:
                collection, _, key = (edge.get("_from") or "").partition("/")
                if edge.get("from_collection"):
                    collection, key = edge["from_collection"], edge.get("from_id")
                if collection != CollectionNames.RECORDS.value or not key:
                    continue
                doc = await tx_store.get_record_by_key(key, raise_on_error=True) or {}
                if not doc or doc.get("recordGroupId") == group.id or doc.get("externalRecordId") in keep:
                    continue
                if not doc.get("recordGroupId") and not any(
                    record_group_id_from_edge(e) not in (None, group.id)
                    for e in await tx_store.get_edges_from_node(
                        f"{CollectionNames.RECORDS.value}/{key}", CollectionNames.BELONGS_TO.value, raise_on_error=True,
                    ) or []
                ):
                    # Its only group: without it the record would belong nowhere.
                    continue
                await self._drop_shared_groups(tx_store, key, [group.id])
                refreshes.append((doc.get("virtualRecordId"), connector_id))
        if refreshes:
            await self._access_changed([connector_id])
            await self._publish_membership_sync(refreshes)
        return len(refreshes)

    @retry_on_deadlock()
    async def link_shared_records(
        self, connector_id: str, external_group_id: str, external_record_ids: Iterable[str],
    ) -> int:
        """Share stored records into a record group (a user's "Shared with Me") they are not in yet: the membership and
        hierarchy edges a shared-with-me write gives. A record not stored, in the trash, or whose own group this is, is
        left alone, and a linked record's membership is published again. Reads raise, so a failed read links nothing.
        Returns how many were linked. Unlicensed (``skips_permission_writes``), none is."""
        if await self.skips_permission_writes(connector_id):
            return 0
        records, groups = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value
        refreshes: list[tuple[str, str]] = []
        # explicit: a membership edge committed without its hierarchy edge would read
        # as already linked on the retry.
        async with self.data_store_provider.transaction(explicit=True) as tx_store:
            group = await tx_store.get_record_group_by_external_id(
                connector_id=connector_id, external_id=external_group_id,
            )
            if not group:
                return 0
            for external_id in dict.fromkeys(external_record_ids):
                record = await tx_store.get_record_by_external_id(
                    connector_id, external_id, RecordVisibility.LIVE, raise_on_error=True,
                )
                if record is None or group.id == record.record_group_id or (
                    record.external_record_group_id == external_group_id
                ):
                    continue
                attached = {
                    record_group_id_from_edge(edge)
                    for edge in await tx_store.get_edges_from_node(
                        f"{records}/{record.id}", CollectionNames.BELONGS_TO.value, raise_on_error=True,
                    ) or []
                }
                if group.id in attached:
                    continue
                await tx_store.create_record_group_relation(record.id, group.id)
                await self._create_hierarchy_edge(tx_store, group.id, groups, record.id, records)
                refreshes.append((record.virtual_record_id, connector_id))
        if refreshes:
            await self._access_changed([connector_id])
            await self._publish_membership_sync(refreshes)
        return len(refreshes)

    async def delete_unseen_record_groups(
        self, connector_id: str, external_ids: dict[str, str], seen: FullSyncSeen, keep: Collection[str] = (),
    ) -> bool:
        """Delete the record groups (id -> external id) a complete full sync did not see, each with its subtree,
        unless a group or record of that subtree was seen or is in ``keep`` (trashed, uploaded):
        ``on_record_group_deleted`` would take those too. False when a delete failed, so another full sync is owed."""
        for group_id, external_id in external_ids.items():
            async with self.data_store_provider.transaction() as tx_store:
                # A group under one deleted earlier in this loop went with it.
                if not await tx_store.get_record_group_by_external_id(connector_id=connector_id, external_id=external_id):
                    continue
                group_ids, record_ids, _ = await self._collect_group_subtree(tx_store, group_id)
            if any(seen.has(CollectionNames.RECORD_GROUPS.value, g) for g in group_ids) or any(
                seen.has(CollectionNames.RECORDS.value, r) or r in keep for r in record_ids
            ):
                self.logger.debug("Full sync delete: record group %s kept, part of it was seen", group_id)
                continue
            if not await self.on_record_group_deleted(external_id, connector_id):
                return False
        return True

    @staticmethod
    async def _collect_group_subtree(
        tx_store: TransactionStore, group_id: str
    ) -> tuple[list[str], list[str], dict[str, tuple[str | None, set[str]]]]:
        """The group, its descendant groups, the records whose own group is one of
        them, and the other records shared into them: by record id, its VRID and
        the groups of the subtree it belongs to."""
        group_ids: list[str] = []
        members: dict[str, set[str]] = {}
        seen = {group_id}
        pending = [group_id]
        while pending:
            current = pending.pop()
            group_ids.append(current)
            for edge in await tx_store.get_edges_to_node(
                f"{CollectionNames.RECORD_GROUPS.value}/{current}", CollectionNames.BELONGS_TO.value
            ):
                # Arango returns `_from`; Neo4j returns from_collection and from_id.
                collection, _, key = (edge.get("_from") or "").partition("/")
                if edge.get("from_collection"):
                    collection, key = edge["from_collection"], edge.get("from_id")
                if collection == CollectionNames.RECORDS.value and key:
                    members.setdefault(key, set()).add(current)
                elif collection == CollectionNames.RECORD_GROUPS.value and key and key not in seen:
                    seen.add(key)
                    pending.append(key)
        record_ids: list[str] = []
        shared: dict[str, tuple[str | None, set[str]]] = {}
        # shortcut: one read per member; batch it with a provider read of members and their recordGroupId if group deletes get slow.
        for record_id, in_groups in members.items():
            doc = await tx_store.get_record_by_key(record_id, raise_on_error=True) or {}
            own_group = doc.get("recordGroupId")
            if own_group and own_group not in seen:
                shared[record_id] = (doc.get("virtualRecordId"), in_groups)
            else:
                record_ids.append(record_id)
        return group_ids, record_ids, shared


    async def _delete_group_organization_edges(self, tx_store, group_internal_id: str) -> None:
        """Delete BELONGS_TO edges between group and organization."""
        try:
            # Delete the BELONGS_TO edge from group to organization
            edge_deleted = await tx_store.delete_edge(
                from_id=group_internal_id,
                from_collection=CollectionNames.GROUPS.value,
                to_id=self.org_id,
                to_collection=CollectionNames.ORGS.value,
                collection=CollectionNames.BELONGS_TO.value
            )

            if edge_deleted:
                self.logger.debug(f"Deleted BELONGS_TO edge from group {group_internal_id} to org {self.org_id}")
            else:
                self.logger.debug(f"No BELONGS_TO edge found from group {group_internal_id} to org")

        except Exception as e:
            self.logger.error(f"Error deleting organization edges for group {group_internal_id}: {e}")

    @retry_on_deadlock()
    async def add_permission_to_record(self, record: Record, permissions: list[Permission]) -> None:
        """Add permissions to a record."""

        await self.limit_if_licence_lapsed([record.connector_id])
        # A re-index started before a sync does not save over what the sync saved.
        async with self._sync_transaction() as tx_store:
            await self._handle_record_permissions(record, permissions, tx_store)

    @retry_on_deadlock()
    async def replace_record_grants(self, record: Record, permissions: list[Permission]) -> None:
        """Replace every grant a stored record has of its own, whoever holds it, by these, in one write. What it
        inherits, and everything else about it, stays as stored; the full sync in progress is told nothing. Refused like
        every other save when a re-index asks for it and a sync has run since it read the source."""
        await self.limit_if_licence_lapsed([record.connector_id])
        async with grant_fence().shared(), self._delete_transaction() as tx_store:
            await self._handle_record_permissions(record, permissions, tx_store, replace=True)
        await self._access_changed([record.connector_id])

    @retry_on_deadlock()
    async def stop_inheriting_permissions(self, record_id: str, connector_id: str) -> None:
        """Remove the record's edges to the records it inherits permissions from. Its own grants stay. A failed read
        of the edges raises, so nothing is left unremoved."""
        if await self.skips_permission_writes(connector_id):
            return
        async with self.data_store_provider.transaction() as tx_store:
            inherited = await self._drop_inherit_edges(tx_store, record_id)
        if inherited:
            await self._access_changed([connector_id])

    @retry_on_deadlock()
    async def hide_placeholder(self, stub: Record, name: str) -> None:
        """Give a placeholder ``name`` and stop it inheriting, so it shows nobody what it was made from. The inherit
        edge stays where permission writes are skipped; the name is written either way. A failure raises."""
        skip = await self.skips_permission_writes(stub.connector_id)
        # True until the edges are read: on Neo4j without explicit transactions a delete commits on its own, so a
        # later failure leaves it done and the retry finds no edge to report.
        dropped = not skip
        try:
            async with self.data_store_provider.transaction() as tx_store:
                dropped = False if skip else await self._drop_inherit_edges(tx_store, stub.id)
                if stub.record_name != name:
                    await tx_store.batch_update_nodes([{"id": stub.id, "recordName": name}], CollectionNames.RECORDS.value)
        finally:
            if dropped:
                await self._access_changed([stub.connector_id])

    @retry_on_deadlock()
    async def forget_record_place(self, record: Record) -> bool:
        """Take a stored record out of the folder ``record`` names, or off its group's root, and stop it inheriting,
        until a sync places it again. It stays in its group and keeps its own grants. Nothing is written when the
        record is gone, was placed elsewhere since ``record`` was read, or has no place left to leave. The last drops the
        cached access lists too: an earlier run may have stopped between its write and that. Returns whether it was
        written."""
        if await self.skips_permission_writes(record.connector_id):
            return False
        # One real transaction on every store: stopped partway, the record would keep the folder without inheriting
        # from it, and a later sync would take that folder as its place.
        async with self.data_store_provider.transaction(explicit=True) as tx_store:
            stored = await tx_store.get_record_by_external_id(
                record.connector_id, record.external_record_id, raise_on_error=True
            )
            if (
                stored is None or stored.id != record.id
                or stored.parent_external_record_id != record.parent_external_record_id
                or stored.record_group_id != record.record_group_id
            ):
                return False
            inherited = await self._drop_inherit_edges(tx_store, stored.id)
            placed = bool(inherited or stored.parent_external_record_id)
            if stored.parent_external_record_id:
                await tx_store.delete_parent_child_edge_to_record(stored.id)
                await tx_store.batch_update_nodes(
                    [{"id": stored.id, "externalParentId": None}], CollectionNames.RECORDS.value
                )
                unplaced = stored.model_copy(update={"parent_external_record_id": None, "inherit_permissions": False})
                await self._link_record_to_group(unplaced, stored.record_group_id, tx_store, stored)
        await self._access_changed([record.connector_id])
        return placed

    async def _drop_inherit_edges(self, tx_store: TransactionStore, record_id: str) -> bool:
        """Remove the record's edges to what it inherits from; whether it had any. A failed read raises."""
        edges = await tx_store.get_edges_from_node(
            f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.INHERIT_PERMISSIONS.value,
            raise_on_error=True,
        )
        for edge in edges:
            parent_collection, _, parent_id = str(edge.get("_to") or "").partition("/")
            if not parent_id:
                continue
            if parent_collection == CollectionNames.RECORD_GROUPS.value:
                await tx_store.delete_inherit_permissions_relation_record_group(record_id, parent_id)
            else:
                await tx_store.delete_inherit_permissions_relation_record(record_id, parent_id)
        return bool(edges)

    async def drop_indexed_copies(
        self, records: list[Record], connector_id: str, *, indexing_off: bool = False,
    ) -> None:
        """Take records out of search until they are indexed again: their stored copy holds content that must no
        longer be served.

        Each record also leaves its virtual record for a new, empty one. An event sent before the drop reads the
        virtual record from the record first, so it can neither bring the old copy back nor write over it for a
        record that still shares it; nor is the record a duplicate of an indexed one, its checksum being gone. The
        old copy stays with the records that share it, or goes with the orphan sweep. A run that already read the
        record cannot finish on what it read (``run_copy``).

        Queues nothing: what is read now may be the very copy taken out, so the caller queues them
        (``queue_waiting_records``) once a new read gives the content wanted. Until then they are NOT_STARTED,
        which a save queues, changed or not (it never re-sends what is stored QUEUED).
        A record with indexing switched off leaves search and stays off; with ``indexing_off`` (a filter turned these
        off since they were stored) all of them end switched off, where nothing queues them."""
        graph = self.data_store_provider.graph_provider
        ids = [r.id for r in records if r.id]
        while ids:
            chunk, ids = ids[:500], ids[500:]
            docs = await graph.get_nodes_by_field_in(CollectionNames.RECORDS.value, "_key", chunk, raise_on_error=True)
            left = {**dict.fromkeys(chunk), **{doc.get("_key") or doc.get("id"): doc.get("virtualRecordId") for doc in docs}}
            vrids = sorted({vrid for vrid in left.values() if vrid})
            sharers = await graph.get_nodes_by_field_in(
                CollectionNames.RECORDS.value, "virtualRecordId", vrids, raise_on_error=True) if vrids else []
            shared = sorted({doc["virtualRecordId"] for doc in sharers if (doc.get("_key") or doc.get("id")) not in left})
            fence = leaving_vrids(graph, set(chunk), shared, self.logger) if shared and scope_fields_enabled() else contextlib.nullcontext()
            async with fence, self.data_store_provider.transaction() as tx_store:
                now = get_epoch_timestamp_in_ms()
                updates = []
                for record_id in chunk:
                    stored = await tx_store.get_record_by_key(record_id, raise_on_error=True)
                    if not stored:
                        continue
                    if stored.get("virtualRecordId") != left[record_id]:
                        ids.append(record_id)  # moved since the sharers were read: another round, fenced for where it is now
                        continue
                    dropped = {HAS_INDEXED_COPY: False, "virtualRecordId": new_time_ordered_id(),
                               PENDING_VIRTUAL_RECORD_ID: None, "md5Checksum": None, INDEXED_REVISION_FIELD: None,
                               "contentRev": None, **dict.fromkeys(REVISION_BOUND_FIELDS),  # a stage job of the old content finds its revision gone
                               **embed_resume.cleared_fields()}
                    if stored.get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value:
                        dropped |= {PARSE_NOW_STATUS: None}
                    elif indexing_off:
                        dropped |= {PARSE_NOW_STATUS: None, "reason": None, "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value}
                    else:
                        # A stored parse-now copy is served by id too: it waits for the new copy like search does.
                        # The old reason goes too: a queued record shows its reason, and an earlier attempt's would read as why it waits now.
                        dropped |= {"indexingStatus": ProgressStatus.NOT_STARTED.value, "queuedAtTimestamp": now, "reason": None,
                                    PARSE_NOW_STATUS: ProgressStatus.QUEUED.value, **run_reference(stored, WriteKind.QUEUE, now)}
                    updates.append((record_id, dropped, {name: stored.get(name) for name in ("virtualRecordId", "indexingStatus")}))
                if updates:
                    # Only as it was read: a run or a twin's attach may move it in between, off the copy fenced here.
                    written = set(await graph.update_nodes_fields_if_match(
                        CollectionNames.RECORDS.value, updates, transaction=tx_store.txn))
                    ids += [record_id for record_id, *_ in updates if record_id not in written]
            # The points of a shared copy still name this connector's containers.
            await self._publish_membership_sync([(vrid, connector_id) for vrid in shared])
        if records:
            await self._access_changed([connector_id])

    @staticmethod
    def _waits_to_be_queued(stored: Mapping[str, Any], refusals: Collection[str]) -> bool:
        status, reason = stored.get("indexingStatus"), stored.get("reason") or ""
        return status == ProgressStatus.NOT_STARTED.value or (
            status == ProgressStatus.FAILED.value and any(refusal in reason for refusal in refusals))

    async def _switch_off_waiting(self, record_ids: list[str], refusals: Collection[str]) -> set[str]:
        """Switch off those that wait to be queued with no copy in search. One whose old copy is still served is left to be
        queued: an indexed record is kept current whatever its filter says now (``_saved_indexing``). Each write checks both
        again, as a run may finish the record after it was read here."""
        graph, off = self.data_store_provider.graph_provider, set()
        for stored in await graph.get_nodes_by_field_in(CollectionNames.RECORDS.value, "_key", record_ids, raise_on_error=True):
            record_id = stored.get("_key") or stored.get("id")
            if self._waits_to_be_queued(stored, refusals) and await graph.update_node_fields_if(
                record_id, CollectionNames.RECORDS.value, {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value},
                [Cond("indexingStatus", EQ, stored["indexingStatus"]), Cond(HAS_INDEXED_COPY, NOT_TRUE)],
                unset=["reason", PARSE_NOW_STATUS],
            ):
                off.add(record_id)
        return off

    async def queue_waiting_records(
        self, records: list[Record], connector_id: str, *, indexing_off: bool = False, refusals: Collection[str] = (),
    ) -> None:
        """Queue a forced reindex of those of ``records`` that are stored NOT_STARTED: they want indexing and no
        event of theirs was acknowledged. One that cannot be read or sent holds up no other and stays
        NOT_STARTED, so the next call sends it. ``indexing_off``: their filter was turned off since
        (``_switch_off_waiting``). ``refusals``: reasons a connector refused a read with that no longer hold for these
        records; one that failed with such a reason is queued too."""
        ids = [r.id for r in records if r.id]
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            try:
                if indexing_off:
                    switched_off = await self._switch_off_waiting(batch, refusals)
                    batch = [i for i in batch if i not in switched_off]
                    if not batch:
                        continue
                # From the stored document: a typed record does not carry the reason.
                docs = await self.data_store_provider.graph_provider.get_nodes_by_field_in(
                    CollectionNames.RECORDS.value, "_key", batch, raise_on_error=True)
                waits = {doc.get("_key") or doc.get("id"): doc for doc in docs if self._waits_to_be_queued(doc, refusals)}
                batch = list(waits)
                if not batch:
                    continue
                refused = [i for i, doc in waits.items() if doc.get("indexingStatus") == ProgressStatus.FAILED.value]
                if refused:
                    # Only a NOT_STARTED record is marked queued after its event is sent; left FAILED, the next call sends it again.
                    # One whose reset did not apply was taken by another caller, which sends it.
                    lost = set(refused) - set(await self.data_store_provider.compare_and_set_indexing_status(
                        refused, ProgressStatus.FAILED.value, ProgressStatus.NOT_STARTED.value))
                    batch = [i for i in batch if i not in lost]
                    if not batch:
                        continue
                # A read by type returns plain ``Record``s, which carry no reindex event.
                typed = (await self.get_typed_records_by_ids(batch, raise_on_error=True)).values()
                # Indexing may have moved one on since it was read: a forced event would index it again.
                waiting = [r for r in typed if r.indexing_status == ProgressStatus.NOT_STARTED.value]
                queued = await self.reindex_existing_records(waiting, automatic=True)
            except Exception as e:
                self.logger.warning("Connector %s: %d records wait to be queued: %s",
                                    connector_id, len(batch), type(e).__name__)
                continue
            if len(queued) < len(waiting):
                self.logger.info("Connector %s: %d of %d records were not queued here",
                                 connector_id, len(waiting) - len(queued), len(waiting))

    async def resume_inheriting_permissions(
        self, record_id: str, connector_id: str, *, parent_record_id: str | None = None,
        record_group_id: str | None = None,
    ) -> None:
        """Undo stop_inheriting_permissions: inherit again from the parent record, or from the group when
        the record hangs off it."""
        if await self.skips_permission_writes(connector_id):
            return
        async with self.data_store_provider.transaction() as tx_store:
            if parent_record_id:
                await tx_store.create_inherit_permissions_relation_record(record_id, parent_record_id)
            elif record_group_id:
                await tx_store.create_inherit_permissions_relation_record_group(record_id, record_group_id)
            else:
                return
        await self._access_changed([connector_id])

    @retry_on_deadlock()
    async def delete_group_permission_from_record(self, record_id: str, group_external_id: str, connector_id: str) -> None:
        """Delete a group's (by its id at the source) permission edge to a record. A group the store does not hold
        has no edge; a failed read of it raises, so nothing is left unremoved."""
        if await self.skips_permission_writes(connector_id):
            return
        async with self._removal_transaction() as tx_store:
            group = await tx_store.get_user_group_by_external_id(connector_id, group_external_id, raise_on_error=True)
            if group is None:
                return
            deleted = await tx_store.batch_delete_edges([{
                "from_id": group.id,
                "from_collection": CollectionNames.GROUPS.value,
                "to_id": record_id,
                "to_collection": CollectionNames.RECORDS.value,
            }], collection=CollectionNames.PERMISSION.value)
        if deleted:
            await self._access_changed([connector_id])

    @retry_on_deadlock()
    async def delete_permission_from_record(
        self, record_id: str, user_email: str, connector_id: str | None = None
    ) -> None:
        """Delete permissions from a record.

        ``connector_id`` is the record's connector, read from the record when not
        given -- before the delete, and loudly: once the edge is gone a retry
        finds nothing to delete and could never drop the search cache."""

        if connector_id is None:
            # Read before the write transaction: the licence check below may have to limit the connector, which it
            # cannot do inside a store transaction (``AccessLimitOwed``).
            async with self.data_store_provider.transaction() as tx_store:
                stored = await tx_store.get_record_by_key(record_id, raise_on_error=True)
            connector_id = (stored or {}).get("connectorId")
        await self.limit_if_licence_lapsed([connector_id])
        async with self._removal_transaction() as tx_store:
            # A user who could not be read is not a user who is not there: returning
            # here on a failed read would leave the permission in place unreported.
            user = await tx_store.get_user_by_email(user_email, raise_on_error=True, org_id=self.org_id)
            if await self.skips_permission_writes(connector_id):
                return
            # With the connector's accounts in the graph, the grant may sit on the account that holds the address.
            graph = await self._account_graph(connector_id)
            holders = [(user.id, CollectionNames.USERS.value)] if user else []
            holders += [(k, ACCOUNTS) for k in (await graph.holding(tx_store, user_email) if graph else [])]
            if not holders:
                self.logger.warning(f"No user to remove from record {record_id}: nobody has the address")
                return

            # Not delete_edge: ArangoDB's answers False when the delete fails, which
            # read here as "nothing to delete" and left the user with the permission.
            deleted = await tx_store.batch_delete_edges(
                [{"from_id": key, "from_collection": coll, "to_id": record_id, "to_collection": CollectionNames.RECORDS.value}
                 for key, coll in holders],
                collection=CollectionNames.PERMISSION.value,
            )


        if deleted:
            await self._access_changed([connector_id])
            self.logger.debug(f"Deleted permission from record {record_id} for user {getattr(user, 'id', None)}")
        else:
            self.logger.warning(f"No permission on record {record_id} to delete for user {getattr(user, 'id', None)}")

    async def remove_user_grants_from_records(
        self, record_ids: list[str], user_emails: set[str], connector_id: str, *, batch: int = 500
    ) -> int:
        """Delete the permission edges these users hold on these records themselves (not grants through groups or
        anything a record inherits), a batch of records at a time: each record's incoming edges are read, and the
        users' edges among them deleted in one write. Returns how many went. A failed read raises, so nothing is
        left unremoved unreported. When only the source-account setting cannot be read, the users' own go first
        (``SourceAccountModeUnread``)."""
        if await self.skips_permission_writes(connector_id):
            return 0
        if not record_ids or not user_emails:
            return 0
        removed = 0
        # Dropped even when a later batch raises: on Neo4j without explicit transactions an earlier batch's deletes
        # have already committed, and a retry finds nothing left to report.
        async with self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            # With the connector's accounts in the graph, a grant may sit on the account that holds the address.
            graph, unread = await self._account_graph_for_removal(connector_id)
            holders: set[tuple[str, str]] = set()
            for email in sorted(user_emails):
                user = await tx_store.get_user_by_email(email, raise_on_error=True, org_id=self.org_id)
                if user is not None and user.id:
                    holders.add((CollectionNames.USERS.value, user.id))
                if graph:
                    holders.update((ACCOUNTS, key) for key in await graph.holding(tx_store, email))
            for start in range(0, len(record_ids) if holders else 0, batch):
                edges: list[dict] = []
                for record_id in record_ids[start:start + batch]:
                    edges.extend(
                        _grant_edge(collection, key, record_id)
                        for collection, key in await self._grant_holders(tx_store, record_id)
                        if (collection, key) in holders
                    )
                if edges:
                    removed += await tx_store.batch_delete_edges(edges, collection=CollectionNames.PERMISSION.value) or 0
        if unread:
            raise unread
        return removed

    async def remove_grants_from_records(self, record_ids: list[str], connector_id: str, *, batch: int = 500) -> int:
        """Delete every permission edge on these records themselves, whoever holds it (what a record inherits stays), a
        batch of records at a time, as ``remove_user_grants_from_records`` reads them. Returns how many went. A failed
        read raises, so nothing is left unremoved unreported. Unlicensed (``skips_permission_writes``), nothing goes."""
        if not record_ids or await self.skips_permission_writes(connector_id):
            return 0
        removed = 0
        try:
            async with self.data_store_provider.transaction() as tx_store:
                for start in range(0, len(record_ids), batch):
                    edges: list[dict] = []
                    for record_id in record_ids[start:start + batch]:
                        edges.extend(
                            _grant_edge(collection, key, record_id)
                            for collection, key in await self._grant_holders(tx_store, record_id)
                        )
                    if edges:
                        removed += await tx_store.batch_delete_edges(edges, collection=CollectionNames.PERMISSION.value) or 0
        except Exception:
            # On Neo4j without explicit transactions an earlier batch's deletes have already committed.
            await self._access_changed([connector_id])
            raise
        if removed:
            await self._access_changed([connector_id])
        return removed

    # A USER grant to someone who is not an org member is an edge from their person node.
    _PRINCIPAL_COLLECTIONS = {
        "USER": CollectionNames.USERS.value,
        "GROUP": CollectionNames.GROUPS.value,
        "PERSON": CollectionNames.PEOPLE.value,
    }

    async def remove_principal_grant(
        self, connector_id: str, record_external_id: str, principal_type: str, principal_id: str,
    ) -> int:
        """Delete the one permission edge a principal (``USER``, ``GROUP`` or ``PERSON``, by its node id) holds on the
        connector's record itself, for a revocation the source announced before its new state is read. Other holders'
        edges and what the record inherits stay. Returns how many edges went (0 or 1). A failed read or write raises.
        Unlicensed (``skips_permission_writes``), nothing goes."""
        collection = self._PRINCIPAL_COLLECTIONS.get(principal_type)
        if collection is None:
            raise ValueError(f"unsupported principal type: {principal_type}")
        if not principal_id or await self.skips_permission_writes(connector_id):
            return 0
        # Dropped even when the write raised: on Neo4j without explicit transactions the delete may have committed.
        async with self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            record = await tx_store.get_record_by_external_id(connector_id, record_external_id)
            if record is None:
                return 0
            edges = [
                _grant_edge(collection, key, record.id)
                for holder_collection, key in await self._grant_holders(tx_store, record.id)
                if holder_collection == collection and key == principal_id
            ]
            if not edges:
                return 0
            return await tx_store.batch_delete_edges(edges, collection=CollectionNames.PERMISSION.value) or 0

    @staticmethod
    async def _grant_holders(tx_store: TransactionStore, record_id: str) -> list[tuple[str, str]]:
        """The collection and key of every principal holding a permission edge on the record itself. A failed read raises."""
        holders = []
        for edge in await tx_store.get_edges_to_node(
            f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.PERMISSION.value, raise_on_error=True,
        ) or []:
            # Arango returns `_from`; Neo4j and PostgreSQL return from_collection and from_id.
            collection, _, key = (edge.get("_from") or "").partition("/")
            if edge.get("from_collection"):
                collection, key = edge["from_collection"], edge.get("from_id")
            if collection and key:
                holders.append((collection, key))
        return holders

    async def _owner_node_ids(self, tx_store: TransactionStore, owner_emails: list[str]) -> list[str]:
        """The nodes a record's stored owner is for these emails, found the way it was linked: the org member with the
        email or, failing that, the person (a record names a person only while no member has that email; one taking it
        over gets their edges). Two reads however many emails there are, the second by each person's (org, email) key. A
        failed read raises."""
        emails = sorted({e.lower() for e in owner_emails if e})
        if not emails:
            return []
        members = await tx_store.get_users_by_emails(emails, raise_on_error=True, org_id=self.org_id)
        owner_ids = {u.id for u in members.values() if u.id}
        unmatched = [e for e in emails if e not in members]
        if unmatched:
            # People's emails are stored lowercased; each is read by the org's (org, email) key. Every person with the
            # address counts: two can share one, and content linked to either must lose its grants.
            for person_ids in (await tx_store.get_people_by_emails(unmatched, self.org_id)).values():
                owner_ids.update(person_ids)
        return sorted(owner_ids)

    async def remove_grants_on_records_owned_by(
        self, connector_id: str, owner_emails: list[str], owned_group_ids: list[str] | None = None,
    ) -> int:
        """Take every grant, whoever holds it, off the connector's records that are these owners' content, for content the
        source now shows to no one: records whose stored owner has one of these emails, and those in the connector's
        record groups with an external id in ``owned_group_ids`` (an owner's own drive, which also holds records written
        before owners were stored). Returns how many edges went. A failed read or write raises, so nothing is left
        unremoved unreported. Unlicensed (``skips_permission_writes``), nothing goes."""
        if await self.skips_permission_writes(connector_id):
            return 0
        groups = sorted({g for g in owned_group_ids or [] if g})
        removed = 0
        try:
            async with self.data_store_provider.transaction() as tx_store:
                owner_ids = await self._owner_node_ids(tx_store, owner_emails)
                if owner_ids or groups:
                    removed = await tx_store.remove_grants_on_records_owned_by(connector_id, owner_ids, groups) or 0
        except Exception:
            # On Neo4j without explicit transactions a delete may have committed before the failure.
            await self._access_changed([connector_id])
            raise
        if removed:
            await self._access_changed([connector_id])
        return removed

    async def get_records_owned_by(
        self, connector_id: str, owner_emails: list[str], owned_group_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """The connector's live records that are these owners' content, found as ``remove_grants_on_records_owned_by``
        finds them, as ``{"externalRecordId", "mimeType"}`` items. A failed read raises."""
        groups = sorted({g for g in owned_group_ids or [] if g})
        async with self.data_store_provider.transaction() as tx_store:
            owner_ids = await self._owner_node_ids(tx_store, owner_emails)
            if not owner_ids and not groups:
                return []
            return await tx_store.get_records_owned_by(connector_id, owner_ids, groups)

    async def get_record_group_grantees(self, connector_id: str, external_group_ids: list[str]) -> dict[str, list[str]]:
        """The ids of the users holding a grant on each of the connector's record groups with these external ids; a group
        no user holds one on, or not stored, is left out. A failed read raises."""
        wanted = sorted({g for g in external_group_ids if g})
        if not wanted:
            return {}
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_record_group_grantees(connector_id, wanted)

    async def get_access_limit(self, connector_id: str) -> str | None:
        """The connector's stored ``accessLimit`` (the licence gate's limit), or None when it has none. Raises when
        the connector cannot be read."""
        app = await self.data_store_provider.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, raise_on_error=True,
        )
        return app.get("accessLimit") if isinstance(app, dict) else None

    async def get_connector_creator(self, connector_id: str) -> dict[str, Any] | None:
        """The graph user who created this connector, in this processor's org, or None when the connector names no
        creator or that user is not stored. A failed read raises."""
        from app.edition_config import user_lookup_scope

        graph = self.data_store_provider.graph_provider
        app = await graph.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        created_by = app.get("createdBy") if isinstance(app, dict) else None
        if not created_by:
            return None
        return await graph.get_user_by_user_id(created_by, raise_on_error=True, **user_lookup_scope(self.org_id))

    async def get_app_creator_user(self, connector_id: str) -> User | None:
        """
        Fetch the creator user for a connector/app by connectorId.
        """
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_app_creator_user(connector_id)

    @retry_on_deadlock()
    async def ensure_team_app_edge(self, connector_id: str) -> None:
        if await self.skips_permission_writes(connector_id):
            return
        async with self.data_store_provider.transaction() as tx_store:
            await tx_store.ensure_team_app_edge(connector_id, self.org_id)

    async def withdraw_team_app_edge(self, connector_id: str) -> None:
        """Take the org's All team off the connector gate: its members pass it again only through their own links."""
        if await self.skips_permission_writes(connector_id):
            return
        async with self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            await tx_store.delete_edge(
                f"all_{self.org_id}", CollectionNames.TEAMS.value,
                connector_id, CollectionNames.APPS.value,
                CollectionNames.USER_APP_RELATION.value,
            )

    @retry_on_deadlock()
    async def remove_open_access_from_record_group(
        self, connector_id: str, external_group_id: str, *, readers_too: bool = False,
    ) -> None:
        """Take the organization's own grant off one of the connector's record groups: the source says it is no longer
        open to everyone, and not who may read it instead. With ``readers_too`` every other grant goes with it where none
        of them is above read; otherwise they all stay. A failed read or write raises. Unlicensed
        (``skips_permission_writes``), nothing goes."""
        if await self.skips_permission_writes(connector_id):
            return
        groups, grants = CollectionNames.RECORD_GROUPS.value, CollectionNames.PERMISSION.value
        async with self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            group = await tx_store.get_record_group_by_external_id(connector_id, external_group_id)
            if group is None:
                return
            if readers_too:
                held = await tx_store.get_edges_to_node(f"{groups}/{group.id}", grants, raise_on_error=True)
                if all(edge.get("role") == PermissionType.READ.value for edge in held or []):
                    await self._write_permission_edges(tx_store, group.id, groups, [], replace=True)
                    return
            await tx_store.delete_edge(self.org_id, CollectionNames.ORGS.value, group.id, groups, grants)

    async def get_nodes_by_filters(
        self,
        collection: str,
        filters: dict,
        return_fields: list[str] | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """``raise_on_error`` raises a failed read instead of answering []."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_nodes_by_filters(
                collection=collection, filters=filters, return_fields=return_fields,
                raise_on_error=raise_on_error,
            )

    async def get_nodes_by_field_in(
        self,
        collection: str,
        field: str,
        values: list,
        return_fields: list[str] | None = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """``raise_on_error`` raises a failed read instead of answering []."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_nodes_by_field_in(
                collection, field, values, return_fields, raise_on_error=raise_on_error,
            )

    @retry_on_deadlock()
    async def batch_update_nodes(self, nodes: list[dict], collection: str) -> bool | None:
        # _sync_transaction: a reindex's path rewrite (Dropbox's moved folders) is checked against its stamp too.
        async with self._sync_transaction() as tx_store:
            return await tx_store.batch_update_nodes(nodes, collection)

    @retry_on_deadlock()
    async def on_pr_file_changes(
        self, pr: Record, changes: "list[FileChangeMetadata]", code_external_id: "Callable[[str], str]",
    ) -> "Linked":
        """Link *pr* to the code files it changed (MODIFIES), replacing its earlier links; see ``pr_links``."""
        # explicit=True: with Neo4j auto-commit on, a delete that committed alone and a failed write after it left
        # the PR with no links; one real transaction keeps the old links on any failure.
        async with self.data_store_provider.transaction(explicit=True) as tx_store:
            return await write_modifies(tx_store, pr, changes, code_external_id)

    @retry_on_deadlock()
    async def delete_parent_child_edge_to_record(self, record_id: str) -> int:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.delete_parent_child_edge_to_record(record_id)

    async def get_file_record_by_id(self, id: str) -> FileRecord | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_file_record_by_id(id)

    async def get_first_user_with_permission_to_node(
        self, node_id: str, node_collection: str
    ) -> User | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_first_user_with_permission_to_node(
                node_id, node_collection
            )

    async def get_record_owner_source_user_email(
        self, record_id: str, *, raise_on_error: bool = False
    ) -> str | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_record_owner_source_user_email(
                record_id, raise_on_error=raise_on_error
            )

    async def get_record_by_conversation_index(
        self, connector_id: str, conversation_index: str, thread_id: str, user_id: str
    ) -> Record | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_record_by_conversation_index(
                connector_id, conversation_index, thread_id, self.org_id, user_id
            )

    @retry_on_deadlock()
    async def remove_user_access_to_connector(
        self, connector_id: str, user_email: str, *, also: Iterable[str] = (),
    ) -> int:
        """Take away everything the user was granted directly on this connector's content and groups, for a
        person the source no longer lets in, and from the users ``also`` names (graph node ids): other PipesHub
        users with the address, which a grant naming it may have reached. Returns how many grants were removed."""
        if await self.skips_permission_writes(connector_id):
            return 0
        removed = 0
        # Dropped even when a later removal fails: one that committed on its own (Neo4j without explicit
        # transactions) has already taken access away.
        async with self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            user = await tx_store.get_user_by_email(user_email, raise_on_error=True, org_id=self.org_id)
            targets = [user.id] if user else []
            for user_id in [*targets, *sorted(set(also) - set(targets))]:
                removed += await tx_store.remove_user_access_to_connector(connector_id, user_id)
        return removed

    @retry_on_deadlock()
    async def remove_user_node_access_to_connector(self, connector_id: str, user_node_id: str) -> int:
        """``remove_user_access_to_connector`` for one user's node (``get_all_app_users`` ids): the grants go, the
        link stays. For an address two users share, where the email does not tell them apart."""
        if await self.skips_permission_writes(connector_id):
            return 0
        async with self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            return await tx_store.remove_user_access_to_connector(connector_id, user_node_id)

    async def get_user_granted_records(self, connector_id: str, user_node_id: str) -> list[dict[str, Any]]:
        """The connector's records the user (graph node id) holds a direct USER grant on. A failed read raises."""
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_user_granted_records(connector_id, user_node_id)

    @retry_on_deadlock()
    async def remove_user_grants(self, connector_id: str, user_node_id: str, record_ids: list[str]) -> None:
        """Delete the user's own direct grants on these records; everyone else's stay."""
        if await self.skips_permission_writes(connector_id):
            return
        if not record_ids:
            return
        async with self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            await tx_store.batch_delete_edges([
                {
                    "from_id": user_node_id,
                    "from_collection": CollectionNames.USERS.value,
                    "to_id": record_id,
                    "to_collection": CollectionNames.RECORDS.value,
                }
                for record_id in record_ids
            ], collection=CollectionNames.PERMISSION.value)

    @retry_on_deadlock()
    async def withdraw_user_from_connector(self, connector_id: str, user_node_id: str) -> int:
        """Take away everything the user holds on the connector directly: their grants and their link to it.
        For a per-user connection that was revoked, went stale or was disconnected."""
        if await self.skips_permission_writes(connector_id):
            return 0
        async with self._drop_access_after({connector_id}), self.data_store_provider.transaction() as tx_store:
            removed = await tx_store.remove_user_access_to_connector(connector_id, user_node_id)
            await tx_store.delete_edge(
                user_node_id, CollectionNames.USERS.value,
                connector_id, CollectionNames.APPS.value,
                CollectionNames.USER_APP_RELATION.value,
            )
        return removed

    @retry_on_deadlock()
    async def remove_user_access_to_record(
        self, connector_id: str, external_id: str, user_id: str
    ) -> None:
        if await self.skips_permission_writes(connector_id):
            return
        async with self.data_store_provider.transaction() as tx_store:
            await tx_store.remove_user_access_to_record(
                connector_id, external_id, user_id
            )
        await self._access_changed([connector_id])

    async def get_record_by_issue_key(
        self, connector_id: str, issue_key: str
    ) -> Record | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_record_by_issue_key(connector_id, issue_key)

    async def get_record_path(self, record_id: str) -> str | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_record_path(record_id)

    async def get_record_by_weburl(self, weburl: str) -> Record | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_record_by_weburl(weburl, self.org_id)

    @retry_on_deadlock()
    async def create_record_relation(
        self, from_record_id: str, to_record_id: str, relation_type: str
    ) -> None:
        async with self.data_store_provider.transaction() as tx_store:
            await tx_store.create_record_relation(
                from_record_id, to_record_id, relation_type
            )

    async def delete_record_by_external_id(
        self, connector_id: str, external_id: str, user_id: str | None = None
    ) -> None:
        """Delete a connector record gone at the source. Its attachments go with it,
        its surviving children are re-pointed at what it hung under and its vectors
        are cleaned up. ``user_id`` is unused: a connector delete needs no role."""
        async with self.data_store_provider.transaction() as tx_store:
            record = await tx_store.get_record_by_external_id(connector_id, external_id)
        if record is None:
            self.logger.warning(f"Record {external_id} not found for connector {connector_id}")
            return
        # The lookup finds a record in the trash too, and it goes like any other.
        result = await self.on_records_deleted_cascade(
            [record.id], connector_id, cascade_children=False, include_trashed_roots=True
        )
        if not (result or {}).get("success", False):
            # The cascade reports a failure; a sync that went on as if the record
            # were gone would never come back to it.
            raise RuntimeError(f"Deletion failed: {(result or {}).get('reason')}")

    @retry_on_deadlock()
    async def delete_records_and_relations(
        self, record_key: str, hard_delete: bool = False
    ) -> None:
        async with self._delete_transaction() as tx_store:
            await tx_store.delete_records_and_relations(
                record_key, hard_delete=hard_delete
            )

    @retry_on_deadlock()
    async def batch_upsert_records(self, records: list[Record]) -> None:
        # A re-index started before a sync does not save over what the sync saved. A real transaction, or the lock on the
        # stored rows would end with the statement that takes it.
        async with self._sync_transaction(explicit=True) as tx_store:
            await tx_store.batch_upsert_records(records)

    async def mark_records_as_blocks(self, records: list[Record]) -> set[str]:
        """Store these records' type as blocks and nothing else of them, since the rest of a record may have changed
        since it was read. Returns the ids written: a record deleted, in the trash or of another organization is not."""
        with for_org(self.org_id, job="mark_records_as_blocks"):
            return set(await self.data_store_provider.graph_provider.update_nodes_if(
                CollectionNames.RECORDS.value,
                {r.id: {"mimeType": MimeTypes.BLOCKS.value, "previewRenderable": False} for r in records},
                [Cond("orgId", EQ, self.org_id), Cond("isDeleted", NOT_TRUE)],
            ))

    async def get_records_by_status(
        self,
        connector_id: str,
        status_filters: list[str] | None,
        limit: int | None = None,
        record_group_id: str | None = None,
        is_placeholder: bool | None = None,
        after_key: str | None = None,
        exclude_statuses: list[str] | None = None,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_records_by_status(
                org_id=self.org_id,
                connector_id=connector_id,
                status_filters=status_filters,
                limit=limit,
                record_group_id=record_group_id,
                is_placeholder=is_placeholder,
                after_key=after_key,
                exclude_statuses=exclude_statuses,
                visibility=visibility,
            )

    async def get_record_by_external_revision_id(
        self, connector_id: str, external_revision_id: str
    ) -> Record | None:
        async with self.data_store_provider.transaction() as tx_store:
            return await tx_store.get_record_by_external_revision_id(
                connector_id, external_revision_id
            )
    #IMPORTANT: DO NOT USE THIS METHOD
    #TODO: When an user is delelted from a connetor we need to delete the userAppRelation b/w the app and user
    # async def on_user_removed(
    #     self,
    #     user_email: str,
    #     connector_name: str
    # ) -> bool:
    #     """
    #     Delete a user and all its associated edges from the database.

    #     Args:
    #         user_email: The email of the user to be removed
    #         connector_name: The name of the connector (e.g., 'DROPBOX')

    #     Returns:
    #         bool: True if the user was successfully deleted, False otherwise
    #     """
    #     try:
    #         async with self.data_store_provider.transaction() as tx_store:
    #             # 1. Look up the user by email
    #             user = await tx_store.get_user_by_email(user_email)

    #             if not user:
    #                 self.logger.warning(
    #                     f"Cannot delete user: User with email {user_email} not found in database"
    #                 )
    #                 return False

    #             if user.is_active:
    #                 self.logger.warning(
    #                     f"Cannot delete user: User with email {user_email} is still active"
    #                 )
    #                 return False

    #             user_internal_id = user.id
    #             user_name = user.full_name

    #             self.logger.debug(f"Deleting user: {user_name} ({user_email}, internal_id: {user_internal_id})")

    #             # Delete the node and edges
    #             await tx_store.delete_nodes_and_edges([user_internal_id], CollectionNames.USERS.value)

    #             self.logger.debug(
    #                 f"Successfully deleted user {user_name} "
    #                 f"(email: {user_email}, internal_id: {user_internal_id}) "
    #                 f"and all associated edges"
    #             )
    #             return True

    #     except Exception as e:
    #         self.logger.error(
    #             f"Failed to delete user {user_email}: {str(e)}",
    #             exc_info=True
    #         )
    #         return False


async def _commenter_state(graph: TransactionStore, record_ids: list[str]) -> dict[str, tuple[int, int]]:
    """For each of ``record_ids`` that stores a ``commenterCount``: that count and how many of its commenter edges reach
    a person. A failed read raises."""
    docs = await graph.get_nodes_by_field_in(
        CollectionNames.RECORDS.value, "_key", record_ids, return_fields=["_key", COMMENTER_COUNT_FIELD],
        raise_on_error=True,
    )
    state: dict[str, tuple[int, int]] = {}
    for doc in docs:
        count = doc.get(COMMENTER_COUNT_FIELD)
        if not isinstance(count, int) or isinstance(count, bool):
            continue
        key = str(doc.get("_key") or doc.get("id"))
        edges = await graph.get_edges_from_node(
            f"{CollectionNames.RECORDS.value}/{key}", CollectionNames.ENTITY_RELATIONS.value, raise_on_error=True,
        )
        state[key] = (count, sum(1 for e in edges or [] if e.get("edgeType") == EntityRelations.COMMENTED_BY.value
                                 and str(e.get("_to") or "").split("/", 1)[0] in _PERSON_COLLECTIONS))
    return state
