import asyncio
import copy
import json
import logging
import weakref
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from logging import Logger
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Optional

from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.connector.listed_authenticators import (
    read_listed_authenticators,
)
from app.connectors.core.base.connector.source_user_listing import (
    Presence,
    SourceUserListing,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    AuthenticatorLink,
    AuthenticatorLinkResult,
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.constants import INTERNAL_CONNECTOR_GROUP_NAME
from app.connectors.core.interfaces.connector.apps import App, AppGroup
from app.connectors.core.interfaces.connector.declaration import (
    ConnectorDeclaration,
    DeclarationError,
)
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOption,
    FilterOptionsResponse,
    SyncFilterCheck,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.sync_progress import (
    NO_PROGRESS,
    NoSyncProgress,
    SyncProgress,
    current_sync_progress,
)
from app.connectors.core.thread_pool import (
    SharedConnectorThreadPool,
    ThreadPoolLease,
    acquire_connector_lease,
)
from app.models.entities import AppUser, AppUserGroup, Record
from app.models.permission import EntityType, Permission, PermissionType
from app.services.cache.invalidation_hooks import notify_principals_changed
from app.services.notification.notification_service import NotificationService
from app.services.notification.types import (
    NotificationOrigin,
    NotificationOutcome,
    NotificationRecipientRole,
    NotificationSeverity,
    NotificationType,
)
from app.services.rate_budget import AccountBudget, account_budget, family_for_connector
from app.sources.client.http.http_client import HTTPClient
from app.sources.client.resilience import ResiliencePolicy
from app.utils import error_class
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

DEFAULT_CONNECTOR_NOTIFICATION_LINK = "workspace/connectors/"
INITIAL_NOTIFICATION_BACKOFF = 3600 * 1000 # 1 hour in ms
MAX_NOTIFICATION_BACKOFF = 604800 * 1000 # 7 days in ms
# A declaration write is one small node update; past this a slow graph must not hold up the sync or setup waiting on it.
DECLARATION_WRITE_TIMEOUT_S = 10.0


class ConnectorInitError(Exception):
    """Raised from a connector's ``init()`` to surface a specific, user-facing
    reason for a setup failure.

    The API layer shows ``str(error)`` to the user instead of the generic
    "Failed to initialize connector" message. Connectors that don't raise it
    just return ``False`` and get the generic message, as before. Background
    callers (factory, event service) already treat any exception from ``init()``
    as a failure, so raising it there is safe."""


class ReaderWrittenInitError(ConnectorInitError):
    """A ``ConnectorInitError`` whose text we wrote ourselves: it names the app and the next step, and quotes nothing from the
    app's answer or from the network. Only such a text is shown when the app is down (``outage_status_for``)."""


def oauth_app_not_linked_error() -> ConnectorInitError:
    """The error for a sign-in connector whose saved settings name no OAuth app.

    Some connectors read their client ID and secret only from a linked OAuth app,
    never from client credentials saved on the connector itself. Without the link
    they cannot start, even when sign-in already succeeded."""
    return ConnectorInitError(
        "This connector is not linked to an OAuth app, so it cannot start. "
        "An admin can fix this on the connector's Authenticate Instance tab: choose "
        "or create an OAuth app and save, then sign in again on the Authorize tab."
    )


class ConnectionCheckResult(BaseModel):
    """Outcome of trying credentials before they are saved. ``message`` is shown to the user."""

    success: bool
    message: str


class ActionItem(BaseModel):
    """Something the connector's admin has to do, shown on the instance card until it is done.

    ``code`` identifies it for the connector; ``title`` and ``message`` are shown as written.
    ``action`` names where in the panel it is done: ``authenticate`` opens the Authenticate tab.
    ``docs_url`` links to the steps; stored as ``docsUrl``, so dump with ``by_alias=True``.
    """

    code: str
    severity: Literal["warning", "error"] = "warning"
    title: str
    message: str
    action: Literal["authenticate"] | None = None
    docs_url: str | None = Field(default=None, serialization_alias="docsUrl")
    # Values for the UI's own wording of a known item (``actionItems.known.<code>``).
    params: dict[str, str] | None = None


def access_limit_kept_item(held_by: str | None = None) -> dict[str, object]:
    """The item of a connector that stays limited (``AccessLimit``) after a full sync that could not account for all it
    holds (part of the source was not read, or nothing was listed), in the stored shape. Composed when the
    connector is listed, from ``accessLimitKept``. ``held_by`` (``accessLimitHeldBy``): how many nodes of each
    collection kept access the sync could not confirm, as JSON; the item then says so."""
    try:
        held = json.loads(held_by) if held_by else {}
    except ValueError:
        held = {}
    if isinstance(held, dict) and held:
        params = {
            "groups": str(held.get(CollectionNames.GROUPS.value, 0) + held.get(CollectionNames.ROLES.value, 0)),
            "places": str(held.get(CollectionNames.RECORD_GROUPS.value, 0)),
            "items": str(held.get(CollectionNames.RECORDS.value, 0)),
        }
        return ActionItem(
            code="access_limit_held",
            title="Access could not be brought back",
            message=(
                "Access to this connector's content stays limited. Some people may not be able to open content here that "
                "they can open in the source. The last full sync could not confirm who has access to some of it. Groups "
                f"and roles: {params['groups']}. Folders, channels and spaces: {params['places']}. Files and other items: "
                f"{params['items']}. Check that the connector's account can read them and their members, then run a full "
                "sync again."
            ),
            params=params,
        ).model_dump(by_alias=True)
    return ActionItem(
        code="access_limit_kept",
        title="Access could not be brought back",
        message=(
            "Access to this connector's content stays limited. Some people may not be able to open content here that they "
            "can open in the source. The last full sync could not confirm all content and access with the source. Run a full "
            "sync again. If this message comes back, check that the connector's account can read everything it syncs, including "
            "groups and roles."
        ),
    ).model_dump(by_alias=True, exclude={"params"})


def replace_action_item(connector: object, code: str, item: ActionItem | None) -> None:
    """Set or clear the connector's item ``code`` for this run, keeping its other items.

    The runner writes ``last_action_items`` only when it is a list, so this always
    leaves one: an empty list clears the card's badge.
    """
    items = [i for i in (getattr(connector, "last_action_items", None) or []) if i.code != code]
    if item is not None:
        items.append(item)
    connector.last_action_items = items


def action_items_json(items: list[ActionItem]) -> str | None:
    """Action items as the app doc stores them: JSON text, or None when nothing is left
    to do, which clears the card's badge."""
    return json.dumps([
        # params is newer than the stored shape; other items keep exactly the keys they had.
        item.model_dump(by_alias=True, exclude={"params"} if item.params is None else None)
        for item in items
    ]) if items else None


class ConnectorSyncSkippedError(Exception):
    """Sync could not run now. Callers log ``code`` and treat the task as
    skipped, not crashed; nothing is persisted."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class IncompleteSyncError(RuntimeError):
    """A sync that finished without writing every project it read: the run fails, but a full sync still removes
    what it saw gone from the parts it read in full (the runner), and the parts it kept as stored stay linked."""


# Held by a sync for its whole run and by a user-link pass, so the two never overlap on one
# connector. Keyed by id, not instance: a connector can be rebuilt between the two.
_SYNC_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


# Strong references to the tasks request_sync starts: the loop keeps only weak ones.
_SYNC_REQUESTS: "set[asyncio.Task[None]]" = set()

# Syncs started per connector in this process. A reindex compares it, so a sync it overlapped is seen even when the
# sync's status writes to the store failed.
_SYNCS_STARTED: dict[str, int] = {}


def note_sync_started(connector_id: str) -> None:
    _SYNCS_STARTED[connector_id] = _SYNCS_STARTED.get(connector_id, 0) + 1


def syncs_started(connector_id: str) -> int:
    return _SYNCS_STARTED.get(connector_id, 0)


def connector_sync_lock(connector_id: str) -> asyncio.Lock:
    lock = _SYNC_LOCKS.get(connector_id)
    if lock is None:
        lock = asyncio.Lock()
        _SYNC_LOCKS[connector_id] = lock
    return lock


async def dispose_connector(connector: object) -> None:
    """Tear down a connector that is being dropped: cleanup(), then close the
    processor's messaging producer if the instance owns it.

    cleanup() alone leaves that producer's broker connection open, one per
    dropped instance, until the process runs out of file descriptors.
    """
    try:
        cleanup = getattr(connector, "cleanup", None)
        if cleanup is not None:
            await cleanup()
    finally:
        if isinstance(connector, BaseConnector):
            await connector.release_entities_processor()


async def publish_connector_declaration(connector: object, graph_provider: "IGraphDBProvider | None" = None) -> bool:
    """:meth:`BaseConnector.publish_declaration` for any connector object; False for one that is not a BaseConnector."""
    if not isinstance(connector, BaseConnector):
        return False
    return await connector.publish_declaration(graph_provider)


async def init_connector(connector: object) -> bool:
    """``init()``, then, once it succeeded, the connector's declaration: what every setup path runs."""
    initialized = await connector.init()
    if initialized:
        await publish_connector_declaration(connector)
    return initialized


class _OfTheRequest:
    """A connector's attribute that each request sets for itself and never sees set by another: one connector answers
    several at once, and a picker may read it only after a wait. Gone with the request that set it."""

    def __set_name__(self, owner: type, name: str) -> None:
        self._held: ContextVar[tuple[object, list[str]] | None] = ContextVar(name, default=None)

    def __get__(self, connector: object, owner: type | None = None) -> list[str]:
        held = self._held.get()
        return held[1] if held is not None and held[0] is connector else []

    def __set__(self, connector: object, value: list[str]) -> None:
        self._held.set((connector, value))


class BaseConnector(ABC):
    """Base abstract class for all connectors"""
    logger: Logger
    data_entities_processor: DataSourceEntitiesProcessor
    data_store_provider: DataStoreProvider
    config_service: ConfigurationService
    app: App
    connector_name: Connectors
    connector_id: str
    scope: str
    created_by: str
    creator_email: Optional[str]
    last_synced_by: Optional[str]
    _notification_service: NotificationService | None
    _notification_cache: dict[str, tuple[int, int]] = {}
    # Set by ConnectorFactory after construction, before init(). Connectors built
    # directly (tests, scripts) fall back to the process-wide pool.
    _shared_thread_pool: SharedConnectorThreadPool | None = None
    # When True, ConnectorFactory hands every instance in an org the same processor
    # (and so one messaging producer), instead of building one per instance. Only
    # safe for connectors whose processor carries no per-instance state.
    shares_org_processor: bool = False
    # Set by ConnectorFactory when it built this instance's processor for it
    # alone, so dispose_connector() closes that processor's broker connection.
    # Left False for a shared org processor, which other instances still use.
    _owns_entities_processor: bool = False
    # True where reading a file can cost the source (a network share recalls a file moved to
    # slower storage): the file-type re-queue then leaves the records for manual indexing and
    # requeue_records takes back only what it can read without that cost.
    REQUEUE_PARKED: bool = False

    # The parents chosen in the form (sites, groups, repositories) that a filter options request was sent.
    _request_filter_context_group_paths = _OfTheRequest()
    _request_filter_context_exclude_group_paths = _OfTheRequest()

    def __init__(
        self,
        app: App,
        logger: Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str
    ) -> None:
        self.logger = logger
        self.data_entities_processor = data_entities_processor
        self.app = app
        self.connector_name = app.get_app_name()
        self.data_store_provider = data_store_provider
        self.config_service = config_service
        self.connector_id = connector_id
        self.scope = scope
        self.created_by = created_by
        # User-given instance name from the connector's apps doc (e.g. "Engineering Jira").
        # Injected post-construction by ConnectorFactory, same as _notification_service.
        self.connector_instance_name: Optional[str] = None
        self.last_synced_by: Optional[str] = None
        # What the last run did, in the connector's own terms (counts, why it stopped); stored on
        # the app doc with the run's outcome so the UI can show it. Flat JSON values only.
        self.last_sync_summary: dict[str, object] | None = None
        # What needs the admin's attention after the last run; stored on the app doc with the
        # run's outcome, in the same write. None leaves what is stored as it is.
        self.last_action_items: list[ActionItem] | None = None
        # What this run could not read or match of who may see the content, for the connector's admin
        # (``permissions/status``): `[{code, items?, container?, fix?, people?}]`. None leaves the stored ones.
        self.last_permission_warnings: list[dict[str, Any]] | None = None
        self.creator_email = None
        # Cached GROUP permission for the pseudo "ConnectorGroup" (see
        # ensure_connector_group_permission). Populated lazily by personal-scope
        # connectors that route all record-group/record access through a single
        # shared internal group instead of a direct user grant.
        self._connector_group_permission: Optional[Permission] = None
        self._notification_service = None
        self._background_tasks: set[asyncio.Task] = set()
        self._resilience: Optional[ResiliencePolicy] = None
        self._resilience_loaded = False
        self._rate_budget: AccountBudget | None = None
        self._rate_budget_loaded = False
        self._thread_pool_lease: ThreadPoolLease | None = None
        self.instance_name: Optional[str] = None

    @property
    def connector_metadata(self) -> dict[str, Any]:
        """Metadata recorded by the ``@Connector`` decorator."""
        return getattr(self.__class__, '_connector_metadata', {})

    @property
    def progress(self) -> "SyncProgress | NoSyncProgress":
        """The running sync's progress, for a connector to report what only it knows.

        ``self.progress.set_units("mailbox", done, total)``, ``expect_total(n)``,
        ``note_filtered("date")``. Outside a sync (a reindex, a webhook) every
        report is dropped, so callers never need to check.
        """
        return current_sync_progress(self.connector_id) or NO_PROGRESS

    @property
    def resilience(self) -> Optional[ResiliencePolicy]:
        """Shared rate limit / retry policy, or None if the connector declares none.

        Built once and cached for the life of the instance: ``init()`` is re-run on
        live connectors after an auth failure, and rebuilding the policy there
        would reset the rate limiter and discard an armed backoff mid-throttle.
        """
        if not self._resilience_loaded:
            self._resilience = ResiliencePolicy.from_config(
                self.connector_metadata.get('resilienceConfig'),
                name=str(self.connector_name),
                logger=self.logger,
            )
            if self._resilience is not None:
                self._resilience.shared = self.rate_budget
            self._resilience_loaded = True
        return self._resilience

    @property
    def rate_budget(self) -> AccountBudget | None:
        """The org's budget for this connector's vendor, which its agent toolsets spend too (G-31); None when the
        vendor has none. Cached for the same reason as ``resilience``."""
        # Read with defaults: Slack reads this in its own __init__, which a subclass may run without this one's.
        if not getattr(self, "_rate_budget_loaded", False):
            org_id = getattr(getattr(self, "data_entities_processor", None), "org_id", None)
            self._rate_budget = account_budget(
                org_id if isinstance(org_id, str) else None,
                family_for_connector(getattr(self, "connector_name", None)),
            )
            self._rate_budget_loaded = True
        return self._rate_budget

    def pace_http_client(self, http_client: object) -> None:
        """Put ``resilience`` under an ``HTTPClient`` a builder shared with the agent toolsets made without one,
        so this sync is paced by the vendor's shared budget (G-31). Before the client's first request."""
        if not isinstance(http_client, HTTPClient) or self.resilience is None:
            return
        own = getattr(http_client, "resilience", None)
        if own is None:
            http_client.use_resilience(self.resilience)
        elif own.shared is None:
            # The builder gave the client its own policy (Confluence's quota-aware retries, main #4553): keep it,
            # and let it spend the same shared budget.
            own.shared = self.resilience.shared

    def _thread_lease(self, max_concurrency: int) -> ThreadPoolLease:
        """This connector's capped share of the shared connector thread pool.

        Acquire from ``init()``, not ``__init__``: the factory injects the pool
        between construction and initialization.
        """
        lease = self._thread_pool_lease
        if lease is None:
            lease = acquire_connector_lease(
                self,
                max_concurrency,
                label=f"{self.connector_name}-{self.connector_id}",
            )
            self._thread_pool_lease = lease
        return lease

    async def _release_thread_lease(self) -> None:
        """Cancel this connector's queued work and await what is in flight.

        The shared pool is deliberately left running — other connectors are using
        it. The closed lease stays on the connector so a sync racing cleanup()
        fails loudly instead of silently falling back to the loop's default
        executor.
        """
        lease = self._thread_pool_lease
        if lease is None:
            return
        try:
            await lease.shutdown_and_drain()
        except Exception as e:
            self.logger.warning(f"Thread lease drain raised; ignoring: {e}")

    @property
    def display_name(self) -> str:
        """The connector's name as shown to the user.

        User-facing errors must use this: they tell the user to go to Connector
        Settings, so the name has to match what they will find there. Prefers
        the specific instance name ("Engineering Docs") over the connector type
        ("Collections"), falling back to the ``@ConnectorBuilder`` metadata —
        which also makes shared base classes (e.g. S3 vs MinIO) report their
        own concrete name.

        Every lookup is defensive: this feeds error messages, so it must never
        raise and mask the failure it is describing.
        """
        # instance_name is set by the stream route, connector_instance_name by ConnectorFactory.
        instance_name = getattr(self, "instance_name", None) or getattr(self, "connector_instance_name", None)
        if instance_name:
            return str(instance_name)
        metadata = getattr(type(self), "_connector_metadata", None)
        if metadata and metadata.get("name"):
            return str(metadata["name"])
        # Fallback for classes registered without the decorator. `Connectors`
        # is not a str-Enum, so str() on a member yields "Connectors.S3".
        connector_name = getattr(self, "connector_name", None)
        if connector_name is None:
            return "the source"
        return getattr(connector_name, "value", None) or str(connector_name)

    def _notification_title(self, event: str) -> str:
        """A notification title that says which connector instance it is about."""
        return f"{self.display_name}: {event}"

    @abstractmethod
    async def init(self) -> bool:
        pass

    async def release_entities_processor(self) -> None:
        """Close the processor's producer if this instance owns it. Never raises."""
        if not self._owns_entities_processor:
            return
        self._owns_entities_processor = False
        try:
            await self.data_entities_processor.cleanup()
        except Exception as e:
            self.logger.warning(f"Failed to close the entities processor of {self.connector_id}: {e}")

    async def on_background_init_failed(self, error: Optional[Exception]) -> None:
        """Called when ``init`` failed while starting a sync in the background, where no
        one sees the error (the API shows its own). ``error`` is what ``init`` raised, or
        None when it returned False. Does nothing by default; must not raise."""
        return

    @abstractmethod
    def test_connection_and_access(self) -> bool:
        raise NotImplementedError("This method should be implemented by the subclass")

    @classmethod
    async def check_connection(
        cls, auth_config: dict[str, Any], logger: Logger, *, public_only: bool = True
    ) -> ConnectionCheckResult:
        """Try auth settings the user has typed but not saved, without creating an instance.

        Connectors that override this get a connection check in the setup form.

        ``public_only`` is the address rule of the scope being set up: personal scope may
        reach public addresses only, team scope follows the deployment setting. A connector
        that dials a host the user typed must apply it before dialling."""
        raise NotImplementedError(f"{cls.__name__} has no connection check")

    @classmethod
    def auth_config_problems(cls, auth_config: dict[str, Any], *, public_only: bool = True) -> list[str]:
        """What is wrong with auth settings about to be saved, each fit to show the user.

        Called with the merged settings a save would store. ``public_only`` is the address
        rule of the instance's scope, taken from the server's record (see
        ``public_only_for_scope``), never from the settings. None by default."""
        return []

    @classmethod
    def sync_filter_problems(cls, sync_values: dict[str, Any]) -> list[str]:
        """What is wrong with sync filter values about to be saved or enabled, each fit to show the user.

        Called with the merged ``filters.sync.values`` a save would store, and on the
        enable toggle. A value is never quoted: it may be an email. None by default."""
        return []

    @classmethod
    def auth_save_problem(
        cls, auth_config: dict[str, Any], stored_auth_config: dict[str, Any] | None, *, public_only: bool = True
    ) -> str | None:
        """Why these auth settings may not be saved, in words for the user; None when they may.

        Unlike ``auth_config_problems``, it also sees what is saved now: ``auth_config`` is
        what the save would store, laid over ``stored_auth_config``, which is None while
        the instance is being created. Checked on the server for every save, so a rule
        holds for API callers as well as the setup form. ``public_only`` is as for
        ``auth_config_problems``."""
        return None

    @classmethod
    def config_action_items(cls, auth_config: dict[str, Any]) -> list[ActionItem] | None:
        """What needs the admin's attention in these saved auth settings, written when they are saved.

        None (connectors that report none) leaves what is stored as it is."""
        return None

    @classmethod
    def supports_connection_check(cls) -> bool:
        return cls.check_connection.__func__ is not BaseConnector.check_connection.__func__

    @abstractmethod
    def get_signed_url(self, record: Record) -> Optional[str]:
        raise NotImplementedError("This method is not supported")

    @abstractmethod
    def stream_record(self, record: Record, user_id: Optional[str] = None, convertTo: Optional[str] = None) -> StreamingResponse:
        raise NotImplementedError("This method is not supported by the subclass")

    @abstractmethod
    def run_sync(self) -> None:
        raise NotImplementedError("This method is not supported")

    @abstractmethod
    def run_incremental_sync(self) -> None:
        raise NotImplementedError("This method is not supported")

    def full_sync_coverage(self) -> FullSyncCoverage:
        """How much of the source the full sync that just returned read.

        Asked once ``run_sync`` has returned from a full sync. The links of the
        records and groups that sync did not write are then removed, except what
        this says it did not read. The default says it read everything, so a node
        it did not write is gone from the source. A connector whose sync reads
        only a date window, that carries on past errors, or whose source only ever
        lists part of itself (a feed), should say so here.
        """
        return FullSyncCoverage()

    async def full_sync_unlinked(self) -> None:
        """Called once a full sync of this connector ran to the end and the platform unlinked every node it did not see,
        so every node still linked was written or kept as stored by that run. Nothing by default."""

    #: Whether a complete full sync deletes the records, record groups, user groups and roles it no longer saw,
    #: instead of only unlinking them. Only for a connector whose ``full_sync_coverage`` reports ``complete``
    #: from real tracking of what it skipped: a sync that drops part of the source silently would delete it.
    full_sync_deletes_unseen: ClassVar[bool] = False

    @abstractmethod
    def handle_webhook_notification(self, notification: dict) -> None:
        raise NotImplementedError("This method is not supported")

    def request_sync(self) -> "asyncio.Task[None]":
        """Ask for a sync of this connector the way a schedule does, for a connector that learns of a change itself
        (a webhook). Never call ``run_sync`` directly for that: only the sync start path takes the connector's lease and
        lock and writes the status and start time a running reindex checks before it writes."""
        from app.core.org_context import spawn_in_request

        task = spawn_in_request(self._request_sync(), name=f"request_sync_{self.connector_id}")
        _SYNC_REQUESTS.add(task)
        task.add_done_callback(_SYNC_REQUESTS.discard)
        return task

    async def _request_sync(self) -> None:
        from app.connectors.core.constants import ConnectorStateKeys
        from app.connectors.core.sync.sync_dispatcher import (
            SubmitResult,
            SyncSpec,
            get_dispatcher,
            submit_or_owe,
        )
        from app.core.org_context import (
            MissingOrgContext,
            SystemContextNotAllowed,
            current,
        )

        dispatcher = get_dispatcher()
        if dispatcher is None:
            self.logger.warning(f"No sync dispatcher configured; cannot request a sync of {self.connector_id}")
            return
        org_id = self.data_entities_processor.org_id
        if not org_id:
            try:
                org_id = current().org_id
            except (MissingOrgContext, SystemContextNotAllowed):
                org_id = None
        if not org_id:
            # The start handler refuses an event without an org, and its redelivery would hold the partition.
            self.logger.error(f"No org for connector {self.connector_id}; its sync request is left to the next sync")
            await self.data_store_provider.graph_provider.update_node(
                self.connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.PENDING_RESYNC: True},
            )
            return
        # A few connectors keep the name as its plain value, not the enum member.
        connector_name = getattr(self.connector_name, "value", self.connector_name)
        spec = SyncSpec(connector_id=self.connector_id, connector_name=connector_name, org_id=org_id)
        result = await submit_or_owe(dispatcher, self.data_store_provider.graph_provider, spec)
        if result is SubmitResult.FAILED:
            self.logger.error(f"Could not request a sync of {self.connector_id}")

    # Names of the zero-argument steps of this connector's own sync that create the user,
    # group and app edges. Empty: the connector is not linked after a user is added (see
    # EntityEventService._link_user_to_connectors).
    user_link_steps: tuple[str, ...] = ()

    async def link_new_users(self) -> None:
        """Run the user and group steps of the sync, without touching content.

        Called after a user is added, holding connector_sync_lock, so never while this
        connector syncs. The steps are the sync's own, so the source alone decides what the
        new user may reach; they must be idempotent.
        """
        # A personal connector inherits a team class's steps, but its records inherit the app:
        # linking other source users would hand them the creator's records.
        if self.scope == ConnectorScope.PERSONAL.value:
            return
        if not self.user_link_steps:
            return
        async with self.removing_listed_authenticator_link_on_failure():
            for step in self.user_link_steps:
                await getattr(self, step)()
        # As a full sync does once its users are read: an authenticator these steps listed loses their link.
        await self.drop_authenticator_link_if_listed(getattr(self, "_user_listing", None))

    @contextmanager
    def _keep_sync_state(self, *names: str) -> Iterator[None]:
        """Leave the named sync bookkeeping fields as they were once the block ends."""
        saved = {name: copy.copy(getattr(self, name)) for name in names}
        try:
            yield
        finally:
            for name, value in saved.items():
                setattr(self, name, value)

    @abstractmethod
    async def cleanup(self) -> None:
        raise NotImplementedError("This method should be implemented by the subclass")

    @abstractmethod
    async def reindex_records(self, record_results: list[Record]) -> None:
        raise NotImplementedError("This method should be implemented by the subclass")

    async def requeue_records(self, records: list[Record]) -> None:
        """Send records already in the graph back to indexing, unchanged at the source.

        The file-type re-queue calls it for records it moved out of FILE_TYPE_NOT_SUPPORTED. The
        default publishes them as they are stored, skipping placeholders and internal records.
        """
        await self.data_entities_processor.reindex_existing_records(records)

    async def records_outside_sync_filters(
        self, records: list[Record], sync_filters: FilterCollection,
    ) -> SyncFilterCheck | None:
        """Which of these stored records the sync filters leave out, asked before a reindex queues them again.

        Every reindex asks, in every mode, stage re-runs and the file-type re-queue
        included, before it changes a status. ``sync_filters`` are the saved ones, read for
        each batch: this instance's own may be stale, or empty in a process that has not
        synced. The reindex removes the records in ``outside`` instead, and neither queues
        nor removes the ``unsure`` ones. A connector that overrides this has its reindex
        stop when its saved filters cannot be read.

        The default checks nothing, so the filters are not even read: every record is reindexed.
        """
        return None

    def connector_declaration(self) -> ConnectorDeclaration | None:
        """What this connector instance writes, per record type: the person roles, how the members of a root record
        are stored, the source fields behind a normalised field and the source values stored as no value
        (``app.connectors.core.interfaces.connector.declaration``). Describe only what the code writes today; a change
        to how something is written raises ``version`` and that part's ``since``.

        Stored on the connector's node at setup, at the start of each sync, and when the connector calls
        :meth:`publish_declaration`. None (the default) declares nothing now and leaves what is stored: a connector
        that learns part of its declaration from the source (a site's field ids) returns None until it has read it."""
        return None

    async def publish_declaration(self, graph_provider: "IGraphDBProvider | None" = None) -> bool:
        """Store :meth:`connector_declaration` on this connector's node; True when it was written.

        Never raises: a declaration that cannot be stored leaves the connector as it was declared before, or
        undeclared, and a reader treats an undeclared connector by what its records show."""
        try:
            declaration = self.connector_declaration()
            if declaration is None:
                return False
            text = declaration.validate()
        except DeclarationError as e:
            # The connector's own code is wrong; the sync goes on without the declaration.
            error_class.log_failure(self.logger, "connector_declaration.refused", e, connector_id=self.connector_id)
            return False
        except Exception as e:
            # Building it can read source data (a site's field names), so the error text may hold it.
            error_class.log_failure(
                self.logger, "connector_declaration.refused", e, include_error_text=False,
                connector_id=self.connector_id,
            )
            return False
        try:
            graph = graph_provider or self.data_store_provider.graph_provider
            written = await asyncio.wait_for(
                graph.set_connector_declaration(self.data_entities_processor.org_id, self.connector_id, text),
                timeout=DECLARATION_WRITE_TIMEOUT_S,
            )
        except Exception as e:
            error_class.log_failure(
                self.logger, "connector_declaration.write_failed", e, include_error_text=False,
                connector_id=self.connector_id,
            )
            return False
        if written is None:
            log_event(self.logger, "connector_declaration.no_connector", level=logging.WARNING, connector_id=self.connector_id)
            return False
        log_event(
            self.logger, "connector_declaration.written" if written else "connector_declaration.unchanged",
            level=logging.INFO if written else logging.DEBUG,
            connector_id=self.connector_id, declaration_version=declaration.version,
        )
        return written

    @classmethod
    @abstractmethod
    async def create_connector(cls, logger, data_store_provider: DataStoreProvider, config_service: ConfigurationService, connector_id: str, data_entities_processor: "DataSourceEntitiesProcessor", **kwargs) -> "BaseConnector":
        raise NotImplementedError("This method should be implemented by the subclass")

    @abstractmethod
    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> FilterOptionsResponse:
        """
        Get dynamic filter options for a specific filter field.

        Args:
            filter_key: The filter field name (e.g., "space_keys", "page_ids")
            page: Current page number for offset-based pagination
            limit: Number of items per page for pagination
            search: Optional search query to filter options
            cursor: Optional cursor for cursor-based pagination (API-specific)

        Returns:
            FilterOptionsResponse object with options and pagination metadata
        """
        raise NotImplementedError("This method should be implemented by the subclass")

    async def get_filter_option_labels(self, filter_key: str, values: list[str]) -> list[FilterOption] | None:
        """The labels of saved values of a dynamic filter, so the form shows them again when it reopens: one option
        per value that still names something, with that value as its id. A value left out names nothing any more.
        None (the default) when this connector cannot look the filter's values up; the form then keeps the labels it
        saved."""
        return None

    def _get_inherited_org_id(self, auth_config: dict) -> str | None:
        return None

    async def _fetch_oauth_config_by_id(
        self,
        oauth_config_id: str,
        connector_type: str,
        auth_config: dict | None = None,
    ) -> dict | None:
        """Fetch a shared OAuth app config."""
        from app.utils.oauth_config import fetch_oauth_config_by_id

        return await fetch_oauth_config_by_id(
            oauth_config_id=oauth_config_id,
            connector_type=connector_type,
            config_service=self.config_service,
            logger=self.logger,
        )

    def get_app(self) -> App:
        return self.app

    def get_app_group(self) -> AppGroup:
        return self.app.get_app_group()

    def get_app_name(self) -> str:
        return self.app.get_app_name()

    def get_app_group_name(self) -> str:
        return self.app.get_app_group_name()

    def get_connector_id(self) -> str:
        return self.connector_id

    async def _load_creator_email(self, *, raise_on_error: bool = False) -> None:
        """
        Load and cache the creator's email for personal scope connectors.

        This is useful for connectors that need to create permissions for the creator.
        Call this in init() if needed (typically for personal scope connectors).

        ``raise_on_error`` raises a failed lookup instead of logging it, so a caller
        can tell a creator it could not read from one who is gone.
        """
        if self.scope == ConnectorScope.PERSONAL.value and self.created_by:
            try:
                async with self.data_store_provider.transaction() as tx_store:
                    user = await tx_store.get_user_by_user_id(
                        self.created_by, raise_on_error=raise_on_error, org_id=self.data_entities_processor.org_id
                    )
                    if user and user.get("email"):
                        self.creator_email = user.get("email")
                        self.logger.debug(f"Read the address of creator {self.created_by}")
            except Exception as e:
                if raise_on_error:
                    raise
                self.logger.warning(f"Could not get user for created_by {self.created_by}: {e}")

    def _connector_group_external_id(self) -> str:
        """Stable per-connector source id for the pseudo ConnectorGroup.

        Prefix kept aligned with the historical GitLab Personal scheme
        (``internal-{connector_id}``) so any existing rows / edges already
        keyed by that external id continue to resolve through the unified
        helper without a one-off migration.
        """
        return f"internal-{self.connector_id}"

    async def ensure_creator_user_app_relation(self) -> None:
        """Upsert only the creator's user-to-app edge.

        Personal connectors reach every record by inheriting up to the app, so
        the creator is linked to the app and nowhere else.
        """
        if not self.creator_email:
            self.logger.warning(
                "Cannot link creator to app for connector %s: no creator email resolved",
                self.connector_id,
            )
            return

        app_name_enum = (
            self.connector_name
            if isinstance(self.connector_name, Connectors)
            else Connectors(self.connector_name)
        )
        creator_member = AppUser(
            app_name=app_name_enum,
            connector_id=self.connector_id,
            source_user_id=f"creator_{self.created_by or self.creator_email}",
            email=self.creator_email,
            full_name=self.creator_email,
            org_id=self.data_entities_processor.org_id,
            is_active=True,
        )
        try:
            await self.data_entities_processor.on_new_app_users([creator_member])
        except Exception as e:
            self.logger.warning(
                "USER_APP_RELATION upsert failed for connector %s creator %s: %s.",
                self.connector_id,
                self.created_by,
                e,
            )

    async def withdraw_app_users_except_creator(self) -> None:
        """Remove every user-app edge of this connector but the creator's.

        For personal connectors whose records inherit the app and that never link an
        authenticated source account: any other edge is access nobody granted (a link
        pass before ``link_new_users`` skipped personal connectors wrote them).

        Fails closed: with no creator email every edge goes, and a failed read or
        withdrawal raises, so the sync stops before writing content those edges reach.
        """
        creator = (self.creator_email or "").lower()
        users = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
        others = [u for u in users if not creator or (u.email or "").lower() != creator]
        if others:
            await self.data_entities_processor.withdraw_app_user_access(self.connector_id, others)

    async def ensure_connector_group_permission(self) -> Optional[Permission]:
        """Upsert the creator's ``USER_APP_RELATION`` edge and a pseudo
        ``AppUserGroup`` named ``ConnectorGroup`` for this connector, then
        return a ``GROUP`` permission that points at the group.

        The group is *internal* — it does not exist in the upstream source. It is
        used by personal-scope connectors so that record-group/record access is
        granted to a single shared group whose only member is the connector creator,
        instead of being granted directly to the creator. New users that should
        access the data later can be added as members of this group without
        rewriting per-record ACLs.

        Two edges are written, in this order:

        1. ``users/<creator> -> apps/<connector_id>`` (``USER_APP_RELATION``):
           created by ``on_new_app_users``. Required by AQL traversals that walk
           ``OUTBOUND user USER_APP_RELATION`` to discover which connectors a
           user can reach (see ``arango_http_provider`` permission lookups).
           Without this edge, records synced under the ConnectorGroup are
           still unreachable from the App side of the graph for the creator.
        2. ``users/<creator> -> groups/<ConnectorGroup>`` (``PERMISSION``):
           created by ``on_new_user_groups``. This is the edge that backs the
           returned ``GROUP`` permission and is what ``_handle_record_permissions``
           resolves when stamping ACLs on record groups / records.

        - ``app_name`` / ``connector_id`` scope the group to this connector instance.
        - ``name`` is the shared display name (``"ConnectorGroup"``).
        - ``source_user_group_id`` is deterministic per connector
          (``internal-{connector_id}``, see ``_connector_group_external_id``),
          so the group is upserted in place across sync runs and
          ``Permission(GROUP, external_id=...)`` resolves back to the same node.

        Returns ``None`` (and does nothing) when ``self.creator_email`` is unset —
        without an identifiable creator there is no useful member to add and the
        group would be unreachable for any human user. ``USER_APP_RELATION``
        failures are logged and swallowed (the GROUP edge is the load-bearing
        one for permissions); only a failed group upsert returns ``None``.

        The resulting permission is cached on ``self._connector_group_permission``,
        so repeat calls within the same sync are no-ops.
        """
        if self._connector_group_permission is not None:
            return self._connector_group_permission

        if not self.creator_email:
            self.logger.warning(
                "Cannot create ConnectorGroup for connector %s: no creator email resolved",
                self.connector_id,
            )
            return None

        source_group_id = self._connector_group_external_id()
        org_id = self.data_entities_processor.org_id

        # Normalize ``connector_name`` to the ``Connectors`` enum: a few
        # subclasses store the string ``.value`` instead of the enum on
        # ``self.connector_name``. Pydantic would coerce on the way in, but
        # being explicit here also gives us a safe ``.value`` for the
        # description string below.
        app_name_enum = (
            self.connector_name
            if isinstance(self.connector_name, Connectors)
            else Connectors(self.connector_name)
        )

        pseudo_group = AppUserGroup(
            app_name=app_name_enum,
            connector_id=self.connector_id,
            source_user_group_id=source_group_id,
            name=INTERNAL_CONNECTOR_GROUP_NAME,
            org_id=org_id,
            description=(
                f"Internal group of users granted access to this {app_name_enum.value} "
                "connector instance"
            ),
        )

        # Lightweight AppUser shell — on_new_user_groups looks members up by
        # email against the PipesHub users collection (see
        # data_source_entities_processor.on_new_user_groups), so the
        # source_user_id only needs to be unique within this connector.
        creator_member = AppUser(
            app_name=app_name_enum,
            connector_id=self.connector_id,
            source_user_id=f"creator_{self.created_by or self.creator_email}",
            email=self.creator_email,
            full_name=self.creator_email,
            org_id=org_id,
            is_active=True,
        )

        # Step 1: ensure the USER -> APP edge (``USER_APP_RELATION``) exists.
        # ``on_new_app_users`` upserts the platform user row (no-op for an
        # existing creator) and writes the ``users/<key> -> apps/<connector_id>``
        # edge that downstream AQL traversals (e.g.
        # ``OUTBOUND user USER_APP_RELATION``) rely on to discover which
        # connectors a user can reach. Without this edge, records synced
        # under the ConnectorGroup are still unreachable from the App side
        # of the graph for the creator.
        #
        # Logged-and-swallowed: a missing App node (rare — the App is created
        # at connector registration on the Node.js side) should not block the
        # group upsert. Permissions still work via the GROUP edge below.
        try:
            await self.data_entities_processor.on_new_app_users([creator_member])
        except Exception as e:
            self.logger.warning(
                "USER_APP_RELATION upsert failed for connector %s creator %s: %s. "
                "Continuing with ConnectorGroup upsert.",
                self.connector_id,
                self.created_by,
                e,
            )

        # Step 2: upsert the ConnectorGroup and the USER -> GROUP membership
        # edge. This is the edge that backs the GROUP permission returned
        # below and is consumed by ``_handle_record_permissions``.
        try:
            await self.data_entities_processor.on_new_user_groups(
                [(pseudo_group, [creator_member])]
            )
        except Exception as e:
            self.logger.error(
                "Failed to upsert ConnectorGroup for connector %s: %s",
                self.connector_id,
                e,
                exc_info=True,
            )
            return None

        self._connector_group_permission = Permission(
            entity_type=EntityType.GROUP,
            external_id=source_group_id,
            type=PermissionType.READ,
        )
        await notify_principals_changed(org_id)  # the creator's app link and group membership are new edges
        self.logger.info(
            "ConnectorGroup ensured for connector %s (members: %s)",
            self.connector_id,
            self.created_by,
        )
        return self._connector_group_permission

    async def register_authenticated_source_user(
        self,
        email: str | None,
        source_user_id: str | None,
        *,
        listing: SourceUserListing | None = None,
    ) -> None:
        """Record which source account this connector is authenticated as, so the user who
        authenticated it resolves that account's permissions for this connector instance.
        Connectors call this after their user sync with the email and id of the source "me"
        account (the id their user sync stores as sourceUserId) and the ``listing`` that sync
        built. The link is removed when the listing shows the authenticator PRESENT and made
        otherwise. A personal connector's account is its user's own, so it needs no listing.
        The id says whether this sync identified the account. Without one (the identity read failed
        or gave nothing) the authenticator's own link is left as it is. With one but no email (the
        account hides it), the account is identified but cannot be linked by email, so the link to
        whatever account came before is removed: it alone passes the connector gate with that
        account's grants. A write that fails rolls back in its transaction and leaves the previous
        link. Never aborts the sync."""
        if not source_user_id:
            self.logger.warning(
                "Connector %s: could not read which source account it is authenticated as; the link from the "
                "user who authenticated it is left as it is", self.connector_id,
            )
        elif not email:
            self.logger.warning(
                "Connector %s: the source account %s it is authenticated as shows no email; the user who "
                "authenticated it will only see what their own email is granted",
                self.connector_id, source_user_id,
            )
            if self.created_by:
                try:
                    await self.data_entities_processor.unlink_authenticator(self.connector_id)
                except Exception as e:
                    self.logger.warning(
                        "Could not remove the link from the user who authenticated connector %s: %s",
                        self.connector_id, e,
                    )
        # Still asked with no email: a listing that shows the authenticator records them listed.
        result = await self._link_authenticator(
            email, source_user_id, presence=await self._authenticator_presence(listing), listing=listing,
        )
        if result is None or result.outcome is not AuthenticatorLink.LINKED:
            return
        await self.notify(
            type=NotificationType.CONNECTOR_INFO,
            severity=NotificationSeverity.INFO,
            title=self._notification_title("You see what the connector's account sees"),
            message=(
                f"You can see what {result.source_email} can see in this connector, "
                "because it signs in as that account."
            ),
            recipient_user_ids=[result.authenticator_user_id],
        )

    async def authenticator_gets_token_view(self, listing: SourceUserListing | None) -> bool:
        """Whether the user who authenticated this connector is given the connector account's view
        (a grant on what the token reads) this sync: unless ``listing`` shows them PRESENT in the
        source or the listed-authenticators marker holds them. A sync that built no listing, or a
        marker that cannot be read, gives nothing. A grant given on an earlier sync is not taken back
        here: a group rewritten from its members drops it, one whose members cannot be read keeps it."""
        if listing is None:
            return False
        email = await self.authenticator_email()
        if not email or listing.presence(email) is Presence.PRESENT:
            return False
        return await self._marker_holds(email) is False

    async def _marker_holds(self, email: str) -> bool | None:
        """Whether the listed-authenticators marker holds this authenticator; None when it cannot be checked."""
        try:
            keys = await read_listed_authenticators(self.config_service, self.connector_id)
            if not keys:
                return False
            user = await self.data_entities_processor.get_app_authenticator_user(self.connector_id, self.created_by)
        except Exception as e:
            self.logger.warning(
                "Connector %s: could not check the listed-authenticators marker; granting nothing new: %s",
                self.connector_id, e,
            )
            return None
        if (user.get("email") or "").strip().lower() != email.strip().lower():
            # Authenticated again between the two reads: the marker was not checked for this user.
            return None
        return (user.get("_key") or user.get("id")) in keys

    async def drop_authenticator_link_if_listed(self, listing: SourceUserListing | None = None) -> None:
        """Remove the authenticator's link when the listed-authenticators marker holds them, or
        when ``listing`` shows them PRESENT. Runs before a sync reads anything, so a sync that
        fails early cannot leave a stale link, and lets a sync that cannot read its own account
        still remove it. Never links and never aborts the sync."""
        if self.scope == ConnectorScope.PERSONAL.value:
            return
        presence = await self._authenticator_presence(listing)
        await self._link_authenticator(
            None, None, presence=Presence.PRESENT if presence is Presence.PRESENT else Presence.UNKNOWN,
            listing=listing,
        )

    @asynccontextmanager
    async def removing_listed_authenticator_link_on_failure(self) -> AsyncIterator[None]:
        """Around a sync's user step: when the step raises, apply what its listing showed so far before the
        error goes on. A page read before the failure may have shown the authenticator, and only a later,
        successful sync would otherwise remove their link. Never links."""
        try:
            yield
        except Exception:
            await self.drop_authenticator_link_if_listed(getattr(self, "_user_listing", None))
            raise

    async def _authenticator_presence(self, listing: SourceUserListing | None) -> Presence:
        """What ``listing`` proves about the user who authenticated this connector."""
        if self.scope == ConnectorScope.PERSONAL.value:
            return Presence.ABSENT
        if listing is None:
            return Presence.UNKNOWN
        return listing.presence(await self.authenticator_email())

    async def _link_authenticator(
        self,
        email: str | None,
        source_user_id: str | None,
        *,
        presence: Presence,
        listing: SourceUserListing | None = None,
    ) -> AuthenticatorLinkResult | None:
        if not self.created_by:
            return None
        if self.scope == ConnectorScope.PERSONAL.value:
            listing = None
        try:
            app_name = (
                None
                if email is None and source_user_id is None
                else self.connector_name
                if isinstance(self.connector_name, Connectors)
                else Connectors(self.connector_name)
            )
            kwargs: dict[str, Any] = {"listing": listing} if listing is not None else {}
            return await self.data_entities_processor.link_authenticator_to_source_user(
                self.connector_id, self.created_by, email, source_user_id, app_name, presence=presence, **kwargs,
            )
        except Exception as e:
            self.logger.warning(
                "Could not update the link from the user who authenticated connector %s to its source account: %s",
                self.connector_id, e,
            )
            return None

    async def authenticator_email(self) -> str | None:
        """Email of the PipesHub user whose credentials this connector runs with: the app's
        ``authenticatedBy``, else its creator, as ``link_authenticator_to_source_user`` resolves
        them. None when neither names a user with an email."""
        try:
            user = await self.data_entities_processor.get_app_authenticator_user(
                self.connector_id, self.created_by,
            )
        except Exception as e:
            self.logger.warning(
                "Connector %s: could not read the user who authenticated it: %s", self.connector_id, e,
            )
            return None
        email = (user or {}).get("email")
        return email.strip() if isinstance(email, str) and email.strip() else None

    async def notify(
        self,
        type: NotificationType,
        severity: NotificationSeverity,
        title: str,
        message: str,
        payload: dict[str, Any] | None = None,
        recipient_user_ids: list[str] | None = None,
        recipient_roles: list[NotificationRecipientRole] | None = None,
    ) -> None:
        """Fire-and-forget: publish a user-visible connector notification to the broker."""
        prepared = self._prepare_notification(
            type, severity, title, message, payload, recipient_user_ids, recipient_roles
        )
        if isinstance(prepared, NotificationOutcome):
            return
        svc, publish_kwargs = prepared

        async def _run() -> None:
            await svc.publish_notification(**publish_kwargs)

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(_run())
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        except RuntimeError:
            # No running loop (e.g. sync tests) — skip scheduling
            self.logger.debug("notify skipped: no running asyncio loop for connector: %s, connector id: %s", self.connector_name, self.connector_id)

    async def notify_and_wait(
        self,
        type: NotificationType,  # noqa: A002 - the same keywords as notify()
        severity: NotificationSeverity,
        title: str,
        message: str,
        payload: dict[str, Any] | None = None,
        recipient_user_ids: list[str] | None = None,
        recipient_roles: list[NotificationRecipientRole] | None = None,
        *,
        suppress_repeats: bool = True,
    ) -> NotificationOutcome:
        """Like ``notify``, but waits for the broker and says what happened.

        For a caller that records a notice as delivered: only SENT means it was.
        A notice that failed to publish does not hold back the next attempt.
        ``suppress_repeats=False`` sends it even when the same notice went out recently.
        """
        user_keys, role_keys = self._notification_keys(
            title, message, *self._notification_recipients(recipient_user_ids, recipient_roles)
        )
        reservations_before = {key: self._notification_cache.get(key) for key in (*user_keys, *role_keys)}
        prepared = self._prepare_notification(
            type, severity, title, message, payload, recipient_user_ids, recipient_roles,
            suppress_repeats=suppress_repeats,
        )
        if isinstance(prepared, NotificationOutcome):
            return prepared
        svc, publish_kwargs = prepared
        def release_reservations() -> None:
            # The suppression check reserved each recipient's backoff before publishing.
            for key, before in reservations_before.items():
                if before is None:
                    self._notification_cache.pop(key, None)
                else:
                    self._notification_cache[key] = before

        try:
            published = await svc.publish_notification(**publish_kwargs) is True
        except asyncio.CancelledError:
            release_reservations()  # a send the caller gave up on (a timeout, a stop) was never delivered
            raise
        except Exception as e:
            self.logger.warning("Notification \"%s\" was not published for connector %s: %s", title, self.connector_id, e)
            published = False
        if published:
            return NotificationOutcome.SENT
        release_reservations()
        return NotificationOutcome.FAILED

    def _prepare_notification(
        self,
        notification_type: NotificationType,
        severity: NotificationSeverity,
        title: str,
        message: str,
        payload: dict[str, Any] | None,
        recipient_user_ids: list[str] | None,
        recipient_roles: list[NotificationRecipientRole] | None,
        *,
        suppress_repeats: bool = True,
    ) -> NotificationOutcome | tuple[NotificationService, dict[str, Any]]:
        svc = self._notification_service
        if not svc or not self.created_by:
            self.logger.debug(
                "notify skipped: no notification service or created_by "
                "associated with connector: %s, connector id: %s \n "
                "Info: self.created_by: %s, self.notification_service: %s",
                self.connector_name,
                self.connector_id,
                self.created_by,
                bool(self._notification_service),
            )
            return NotificationOutcome.SKIPPED
        org_id = getattr(self.data_entities_processor, "org_id", None) or ""
        recipient_user_ids, recipient_roles = self._notification_recipients(recipient_user_ids, recipient_roles)

        if suppress_repeats:
            recipient_user_ids, recipient_roles = self._unsuppressed_recipients(
                title, message, severity, recipient_user_ids, recipient_roles
            )
            if not recipient_user_ids and not recipient_roles:
                return NotificationOutcome.SUPPRESSED

        connector_type = self.connector_name.value if isinstance(self.connector_name, Connectors) else self.connector_name
        if payload and "redirect_link" in payload:
            redirect_link = payload["redirect_link"]
        else:
            redirect_link = DEFAULT_CONNECTOR_NOTIFICATION_LINK + f"{self.scope}/?connectorType={connector_type}"

        return svc, {
            "org_id": str(org_id),
            "origin": NotificationOrigin.CONNECTOR,
            "type": notification_type,
            "severity": severity,
            "title": title,
            "message": message,
            # Its reader's token may be limited to some connectors, so the notice says which one it is about.
            "payload": {"connectorId": self.connector_id, **(payload or {})},
            "redirect_link": redirect_link,
            "recipient_user_ids": recipient_user_ids,
            "recipient_roles": recipient_roles,
        }

    def _notification_recipients(
        self,
        recipient_user_ids: list[str] | None,
        recipient_roles: list[NotificationRecipientRole] | None,
    ) -> tuple[list[str] | None, list[NotificationRecipientRole] | None]:
        """Who a notice goes to: as given, or else the connector's creator and whoever last synced it."""
        if recipient_user_ids or recipient_roles:
            return recipient_user_ids, recipient_roles
        ids = [self.created_by]
        if self.last_synced_by and self.last_synced_by != self.created_by:
            ids.append(self.last_synced_by)
        return ids, recipient_roles

    def _notification_key(self, title: str, message: str, recipient: str) -> str:
        org_id = getattr(self.data_entities_processor, "org_id", None) or ""
        return f"{org_id}:{self.connector_id}:{recipient}:{title}:{message}"

    def _forget_notification(self, title: str) -> None:
        """Start this connector's repeat backoff for one notice title again, whoever it went to and whatever it said:
        its cause cleared, so the next time it comes back is told at once. In this process only, as the backoff is."""
        org_id = getattr(self.data_entities_processor, "org_id", None) or ""
        prefix, marker = f"{org_id}:{self.connector_id}:", f":{title}:"
        for key in [k for k in self._notification_cache if k.startswith(prefix) and marker in k]:
            self._notification_cache.pop(key, None)

    def _notification_keys(
        self,
        title: str,
        message: str,
        recipient_user_ids: list[str] | None,
        recipient_roles: list[NotificationRecipientRole] | None,
    ) -> tuple[dict[str, str], dict[str, NotificationRecipientRole]]:
        """One repeat key per user and per role: one recipient's backoff never holds back or re-sends to another."""
        return (
            {self._notification_key(title, message, f"user:{u}"): u for u in recipient_user_ids or ()},
            {self._notification_key(title, message, f"role:{getattr(r, 'value', r)}"): r for r in recipient_roles or ()},
        )

    def _unsuppressed_recipients(
        self,
        title: str,
        message: str,
        severity: NotificationSeverity,
        recipient_user_ids: list[str] | None,
        recipient_roles: list[NotificationRecipientRole] | None,
    ) -> tuple[list[str], list[NotificationRecipientRole]]:
        """The recipients outside their backoff for this notice; each one returned now has its backoff reserved."""
        user_keys, role_keys = self._notification_keys(title, message, recipient_user_ids, recipient_roles)
        return (
            [u for key, u in user_keys.items() if not self._suppress_notification(key, title, severity)],
            [r for key, r in role_keys.items() if not self._suppress_notification(key, title, severity)],
        )

    def _suppress_notification(self, key: str, title: str, severity: NotificationSeverity) -> bool:

        if severity in [NotificationSeverity.INFO, NotificationSeverity.SUCCESS]:
            return False

        now = get_epoch_timestamp_in_ms()

        if key in self._notification_cache:
            next_allowed_time, backoff = self._notification_cache[key]
            if now < next_allowed_time:
                self.logger.debug(
                    "notification suppressed: \"%s\" already sent recently for connector: %s, connector id: %s",
                    title,
                    self.connector_name,
                    self.connector_id
                )
                return True
            else:
                if now - next_allowed_time > MAX_NOTIFICATION_BACKOFF: # Backoff expired, reset to initial backoff
                    self._notification_cache[key] = (now + INITIAL_NOTIFICATION_BACKOFF, INITIAL_NOTIFICATION_BACKOFF)
                else:
                    new_backoff = min(backoff * 2, MAX_NOTIFICATION_BACKOFF) # Double the backoff (max 7 days)
                    new_next_allowed_time = now + new_backoff
                    self._notification_cache[key] = (new_next_allowed_time, new_backoff)
        else:
            self._notification_cache[key] = (now + INITIAL_NOTIFICATION_BACKOFF, INITIAL_NOTIFICATION_BACKOFF)

        return False

