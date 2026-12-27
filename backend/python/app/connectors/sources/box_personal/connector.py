"""Box Personal: one person's Box, synced for that person alone.

A full sync walks the signed-in user's All Files (folder ``0``), which holds what they own and the folders shared
with them. Later runs read the user's ``changes`` event stream from the position the last run reached, and read each
item an event names again rather than trusting the event. A position Box refuses, or one older than Box keeps
events, is not skipped past: the run walks everything again instead.

The sign-in is a user's OAuth token, renewed only by the platform's refresher (``tokens.py``); the Box SDK never
refreshes it. Records follow the Box connector's shape and carry no grants: they inherit the app, which only the
connector's creator reaches.
"""

from __future__ import annotations

import asyncio
import copy
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    Connectors,
    DeleteSource,
    MimeTypes,
    PermissionModel,
    ProgressStatus,
)
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
    oauth_app_not_linked_error,
)
from app.connectors.core.base.connector.failure_notices import (
    ReconnectRequiredError,
    RenewalUnavailableError,
    SyncIncompleteError,
    SyncRunState,
    reports_failed_sync,
)
from app.connectors.core.base.connector.stream_purpose import is_streaming_for_indexing
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    map_source_status,
    not_found_at_source,
    raise_for_stream_fetch,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
)
from app.connectors.core.constants import IconPaths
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
    FilterOption,
    FilterOptionsResponse,
    FilterSettingsUnavailableError,
    FilterType,
    IndexingFilterKey,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.core.registry.folder_id_scope import (
    Ancestry,
    FolderIdScope,
    FolderIdScoped,
    ScopeOutcome,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.box.connector import BULK_CAP_RETRY_AFTER, item_fields
from app.connectors.sources.box.governor import (
    BudgetExhausted,
    CallClass,
    GovernorRefusal,
    RateGovernor,
    call_class,
)
from app.connectors.sources.box.pickers import (
    FOLDER_FIELDS,
    NOT_A_FOLDER_LINK,
    NOT_FOUND,
    PickerCallFailed,
    folder_label,
    folder_option,
    is_link,
    shared_link_of,
)
from app.connectors.sources.box.scope import ROOT_ID, box_folder_id, value_problems
from app.connectors.sources.box_personal.common.apps import BoxPersonalApp
from app.connectors.sources.box_personal.entries import (
    ITEM_EVENTS,
    SYNC_MARK_EVENTS,
    SYNCED_TYPES,
    WALK_EVENTS,
    FileFilters,
    is_active,
    item_of_event,
    parent_of,
    place_of,
    to_record,
)
from app.connectors.sources.box_personal.tokens import SIGN_IN_AGAIN, BoxTokens
from app.models.entities import AppUser, Record, RecordGroup, RecordGroupType
from app.services.graph_db.common.record_visibility import is_live_record
from app.sources.client.box.box import (
    BoxClient,
    BoxResponse,
    BoxStoredTokenConfig,
)
from app.sources.client.http.read_only import ReadOnlyGuard
from app.sources.external.box.box import BoxDataSource
from app.utils import error_class
from app.utils.api_call import ApiCallError
from app.utils.streaming import create_stream_record_response, stream_content
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence
    from logging import Logger

    from fastapi.responses import StreamingResponse

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import DataStoreProvider

CONNECTOR_NAME = "Box Personal"
BOX_PERSONAL_INFO = (
    "Only you can search the content synced by this connector, whichever Box account you sign in to. "
    "Its email address can differ from the one you use here."
)
FILTERS_KEY = "boxpersonal"
POSITION_KEY = "box_personal_changes"
# What an earlier run could not settle and the next one reads again: folders whose listing failed (nothing stored under
# them is removed until one listing succeeds), and items whose read, write or removal failed.
PENDING_KEY = "box_personal_unlisted_folders"
# Above this many items failing at once it is an outage, not a few bad items: the stream position stays instead, and the
# next run reads the same changes again.
MAX_OWED_ITEMS = 500
# Box keeps a user's events for a limited time; a position not read for longer may have lost changes.
STREAM_MAX_AGE_MS = 14 * 24 * 3600 * 1000
# When the last walk of All Files ran, and where each chosen folder was then, or that it was not found. A chosen folder
# that has moved, gone or come back since asks for a walk: no event names the folders that now lead to it, nor those that
# did before, and what the stream said of it while it was missing was passed over. Kept apart from the stream position,
# whose ``read_at`` every run moves on.
WALK_KEY = "box_personal_full_walk"
# A walk is due this long after the last one, even while the change stream reads fine. An access loss that reaches the
# stream as no event the connector acts on (a collaboration that expires: the user stream has no expiry event) is
# applied only by a walk's sweep, so this bounds how long such an item stays readable here.
FULL_WALK_EVERY_MS = 7 * 24 * 3600 * 1000
# Items a run held back from removal because too many 403s came at once: removed by the next run if Box still
# refuses them then, as a refusal of the caller does not last from one run to the next unnoticed.
HELD_KEY = "box_personal_refusals_held"
# Records that 403 answers may remove in one run or one reindex call (a folder counts with what is stored under it).
# Box gives the same 403 code for an item the user lost and for a token that may not read. All Files is read once
# before the first such removal, which catches a refusal of everything; this bounds what a refusal of everything but
# All Files can take out in one go.
MAX_REFUSED_REMOVALS = 50
# Earlier Box accounts' drives whose delete failed, retried by each run until it lands.
OWED_GROUPS_KEY = "box_personal_groups_to_remove"
WALK_PAGE = 1000
EVENTS_PAGE = 500
# Pages of events read in one run; the next run goes on from where this one stopped.
MAX_EVENT_PAGES = 100
SEARCH_PAGE = 100
BOX_THREADS = 4
# Stored folders above a record followed at most: a loop in stored parents ends there, unplaced.
_MAX_DEPTH = 256
_RECORDS_PAGE = 500


def _as_dict(obj: object) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    return to_dict() if callable(to_dict) else {}


def _kind(record: Record) -> str:
    return "folder" if record.mime_type == MimeTypes.FOLDER.value else "file"


# Outcomes of the folder filter for an item it does not sync.
_LEFT_OUT = (ScopeOutcome.SKIP, ScopeOutcome.UNKNOWN)
WHO_IS_SIGNED_IN = "users_get_user_me"
ACCOUNT_CHANGED = ("The connector was signed in to another Box account while it was syncing, so the sync stopped. The "
                   "next sync reads the new account")


class AccountChangedError(SyncIncompleteError):
    """The token a run renewed belongs to another Box account than the one the run began with."""


def _outermost_first(items: Mapping[str, tuple[str, str | None]]) -> dict[str, str]:
    """Stored items, each a (kind, parent id), by kind in the order to settle them: folders before files, and a folder
    after those above it. Removing one takes what is under it along, which then needs no read of its own."""
    def depth(item_id: str) -> int:
        above, parent = 0, items[item_id][1]
        while parent in items and above < _MAX_DEPTH:
            above, parent = above + 1, items[parent][1]
        return above

    ordered = sorted(items, key=lambda i: (items[i][0] != "folder", depth(i)))
    return {item_id: items[item_id][0] for item_id in ordered}


def _position_refused(response: BoxResponse) -> bool:
    """Box refusing the stored stream position (too old, unknown or malformed): the changes since it cannot be read.

    The position is the only part of the request that changes from run to run, so a 400, 404 or 410 is about it
    whatever Box's text says. Holding such a position would stall every run until it ages out; a walk is always safe.
    """
    return response.status in (400, 404, 410) or "stream_position" in (response.code or "").lower()


# 403 codes about the caller (where it calls from, what its token may do), not about the item: another call may be
# answered otherwise, so they are not Box's settled answer that this user cannot read the item.
_CALLER_REFUSALS = frozenset({
    "access_from_location_blocked",
    "cors_origin_not_whitelisted",
    "insufficient_scope",
    "password_reset_required",
    "rate_limit_exceeded",
    "terms_of_service_required",
    "user_email_confirmation_required",
})


@dataclass
class _Refusals:
    """The 403 removals of one run or one reindex call. ``caller_ok``: whether Box let this connector read All Files,
    asked once before the first such removal. ``earlier``: items the run before held back; ``held``: items this one
    held back."""

    earlier: frozenset[str] = frozenset()
    caller_ok: bool | None = None
    removed: int = 0
    held: set[str] = field(default_factory=set)


def _is_final_answer(response: BoxResponse) -> bool:
    """Box's settled answer that this user cannot read the item: a 404, or a 403 about the item (no access any more,
    a role that may not list the folder, a security policy on it). As in the Box connector, a 403 is settled, so a
    removal of access is applied; a 403 whose code is about the caller is not."""
    if response.status == 404:
        return True
    return response.status == 403 and (response.code or "").lower() not in _CALLER_REFUSALS


@ConnectorBuilder(CONNECTOR_NAME)\
    .in_group("Cloud Storage")\
    .with_description("Sync files and folders from your own Box account")\
    .with_categories(["Storage"])\
    .with_scopes([ConnectorScope.PERSONAL.value])\
    .with_permission_model(PermissionModel.APP_LEVEL)\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name=CONNECTOR_NAME,
            authorize_url="https://account.box.com/api/oauth2/authorize",
            token_url="https://api.box.com/oauth2/token",
            revocation_url="https://api.box.com/oauth2/revoke",
            redirect_uri="connectors/oauth/callback/Box%20Personal",
            # Box lets only root_readwrite download a file's content; root_readonly lists files and answers 403 to
            # every download. The connector itself only reads.
            scopes=OAuthScopeConfig(
                personal_sync=["root_readwrite"],
                team_sync=[],
                agent=[],
            ),
            fields=[
                CommonFields.client_id("Box Developer Console"),
                CommonFields.client_secret("Box Developer Console"),
            ],
            icon_path=IconPaths.connector_icon(Connectors.BOX.value),
            app_group="Cloud Storage",
            app_description="OAuth application for reading your own Box files",
            app_categories=["Storage"],
        )
    ])\
    .with_info(BOX_PERSONAL_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.BOX.value))
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink(
            "Box App Setup",
            "https://developer.box.com/guides/authentication/oauth2/",
            "setup",
        ))
        .add_documentation_link(DocumentationLink(
            "Pipeshub Documentation",
            "https://docs.pipeshub.com/connectors/box/box_personal",
            "pipeshub",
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
        .add_filter_field(CommonFields.modified_date_filter("Filter files by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter files by creation date."))
        .add_filter_field(CommonFields.file_extension_filter())
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .add_sync_custom_field(CommonFields.batch_size_field())
        .with_sync_support(True)
        .with_agent_support(False)
    )\
    .build_decorator()
class BoxPersonalConnector(FolderIdScoped, BaseConnector):
    """One person's Box, synced as that person and readable only by the connector's creator."""

    full_sync_deletes_unseen = True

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
            BoxPersonalApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
        self.connector_name = Connectors.BOX_PERSONAL
        self.connector_id = connector_id
        self.sync_point = SyncPoint(
            connector_id=connector_id,
            org_id=data_entities_processor.org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=data_store_provider,
        )
        self.data_source: BoxDataSource | None = None
        self.box_client: BoxClient | None = None
        self.tokens: BoxTokens | None = None
        self.governor: RateGovernor | None = None
        self.run_state = SyncRunState()
        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()
        self._scope = FolderIdScope()
        self._file_filters = FileFilters()
        self.box_user_id: str | None = None
        # While a run goes: the Box account it reads, and the token last seen to be that account's (``_confirm_account``).
        self._run_user: str | None = None
        self._confirmed_token: str | None = None
        self._confirming = asyncio.Lock()
        # Set when part of Box could not be read this run: the run is not complete, and nothing it did not see goes.
        self._incomplete = False
        # Set only once this run walked all of Box to the end. A run that read the change stream wrote only what
        # changed, so it must never count as a full read, even when the platform asked for a full sync.
        self._walked_all = False
        # Folders whose listing failed this run (not Box's settled answer), items this run could not settle, by type,
        # and what is owed another read (``PENDING_KEY``), now and as last saved.
        self._unlisted: set[str] = set()
        self._unsettled: dict[str, str] = {}
        self._pending: dict[str, str] = {}
        self._pending_saved: dict[str, str] = {}
        # Box users this connector was signed in as before: their records are removed by the next complete walk.
        self._previous_users: set[str] = set()
        self._refusals = _Refusals()
        # Box Personal only reads Box, though its app holds the write scope Box ties downloads to: every client it
        # builds sends through this guard, and a write refused while a sync, a reindex or a stream runs fails it.
        self._read_only = ReadOnlyGuard("Box", self.logger)
        # The 403 budget of reindexing between two syncs: the platform reindexes in batches, one call each, and all of
        # them share one All Files check and one cap, or a reindex of everything could remove a share per batch.
        self._reindex_refusals = _Refusals()
        # When the last walk ran, and where the chosen folders were (``WALK_KEY``); None before any walk was recorded.
        self._walked_at: int | None = None
        self._walked_paths: list[str] | None = None
        # Chosen folders Box could not answer for this run, which says nothing about whether they are still there.
        self._chosen_unread: set[str] = set()

    # ---- set-up ------------------------------------------------------------------------------------------------

    async def init(self) -> bool:
        config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")
        if not config:
            self.logger.error("box_personal.init.no_config")
            return False
        auth_config = config.get("auth") or {}
        oauth_config_id = auth_config.get("oauthConfigId")
        if not oauth_config_id:
            self.logger.error("box_personal.init.no_oauth_app")
            raise oauth_app_not_linked_error()
        oauth_config = await self._fetch_oauth_config_by_id(
            oauth_config_id=oauth_config_id,
            connector_type=Connectors.BOX_PERSONAL.value,
            auth_config=auth_config,
        )
        if not oauth_config:
            self.logger.error("box_personal.init.oauth_app_not_found")
            return False
        app = oauth_config.get("config") or {}
        if not (app.get("clientId") or app.get("client_id")) or not (app.get("clientSecret") or app.get("client_secret")):
            raise ConnectorInitError(
                "The OAuth app linked to this connector has no client ID or secret. "
                "An admin can fix the app on the connector's Authenticate Instance tab."
            )
        access_token = (config.get("credentials") or {}).get("access_token")
        if not access_token:
            raise ConnectorInitError("This connector is not signed in to Box yet. Sign in on the Authorize tab.")

        client = await BoxClient.build_with_config(
            BoxStoredTokenConfig(access_token, pool_size=BOX_THREADS + 2, read_only=self._read_only)
        )
        await client.get_client().create_client()
        if self.data_source is not None:
            self.data_source.close()
        if self.governor is None:
            self.governor = RateGovernor(default_class=CallClass.INCREMENTAL, logger=self.logger)
        self.box_client = client
        self.data_source = BoxDataSource(client, self._thread_lease(BOX_THREADS), governor=self.governor)
        self.tokens = BoxTokens(
            self.connector_id, Connectors.BOX_PERSONAL.value, self.config_service, self.logger, self._install_token,
        )
        self.tokens.access_token = access_token
        self.logger.info("box_personal.init.ready")
        return True

    def _install_token(self, access_token: str) -> None:
        if self.box_client is not None:
            self.box_client.get_client().set_access_token(access_token)

    def _sent_token(self) -> str | None:
        """The token the client sends, which is what Box refuses on a 401. The keeper's copy is not used first: when
        it is unset or behind the client, renewing against it would adopt the very token Box just refused."""
        sent = self.box_client.get_client().get_access_token() if self.box_client is not None else None
        return sent or (self.tokens.access_token if self.tokens is not None else None)

    async def _call(self, name: str, *args: object, **kwargs: object) -> BoxResponse:
        """One data source call; a 401 renews the token once and repeats it. A second 401 is Box's answer about
        the sign-in, not an expired token: ``ReconnectRequiredError``."""
        if self.data_source is None or self.tokens is None:
            raise connector_not_ready(self.display_name)
        confirms = name != WHO_IS_SIGNED_IN
        if confirms:
            await self._confirm_account()
        sent = self._sent_token()
        response: BoxResponse = await getattr(self.data_source, name)(*args, **kwargs)
        if not response.success and response.status == 401:
            await self.tokens.renew(sent)
            if confirms:
                await self._confirm_account()
            response = await getattr(self.data_source, name)(*args, **kwargs)
            if not response.success and response.status == 401:
                raise ReconnectRequiredError(SIGN_IN_AGAIN)
        if confirms:
            # The request reads the token when it leaves, which can be after a wait for the rate limit. A download or a
            # reindex may have put another account's token in by then: its answer, or its refusal, must not be used.
            await self._confirm_account()
        return response

    async def _confirm_account(self) -> None:
        """Stop the run when the token it now sends belongs to another Box account than the one it began with.

        The user may sign in again, as someone else, while a run is going. Read with that account, what this run knows
        of the first one would look gone, and what the second one sees would be written in the first one's drive. Box
        is asked once for each new token; while the token is the same this only compares it."""
        if self._run_user is None:
            return
        async with self._confirming:
            while (token := self._sent_token()) != self._confirmed_token:
                me = await self._call(WHO_IS_SIGNED_IN)
                if not me.success:
                    raise RuntimeError(f"Box did not answer who is signed in (HTTP {me.status})")
                if str(_as_dict(me.data).get("id") or "") != self._run_user:
                    self.logger.warning("box_personal.account.changed_during_run")
                    self._note(ACCOUNT_CHANGED)
                    raise AccountChangedError(ACCOUNT_CHANGED)
                self._confirmed_token = token

    async def test_connection_and_access(self) -> bool:
        if self.data_source is None:
            return False
        try:
            with call_class(CallClass.INTERACTIVE):
                response = await self._call(WHO_IS_SIGNED_IN)
        except ReconnectRequiredError as e:
            raise ConnectorInitError(str(e)) from e
        if response.success:
            return True
        if response.status == 429 or (response.status or 0) >= 500:
            # An outage says nothing about the sign-in: not "check your credentials".
            raise ApiCallError("Box could not answer the connection test", status_code=response.status,
                               retry_after_seconds=response.retry_after)
        self.logger.error("box_personal.connection_test.failed", extra={"status": response.status, "code": response.code})
        return False

    # ---- sync --------------------------------------------------------------------------------------------------

    @reports_failed_sync("Box")
    async def run_sync(self) -> None:
        self._run_user = None
        try:
            with self._read_only.operation():
                await self._sync()
        finally:
            self._run_user = None

    async def _sync(self) -> None:
        self._incomplete = False
        self._walked_all = False
        self._unlisted, self._unsettled = set(), {}
        self._previous_users = set()
        self._refusals = _Refusals(earlier=frozenset(await self._stored_list(HELD_KEY, "items")))
        self._reindex_refusals = _Refusals()
        await self._load_filters()
        if self.tokens is None:
            raise connector_not_ready(self.display_name)
        await self.tokens.load()

        user = await self._signed_in_user()
        self._run_user = self.box_user_id
        await self._grant_creator(user)
        position = await self._stored_position()
        if position is None:
            # Until this run saves a position nothing else names the account by, were it to stop here and the user to
            # sign in as another: its drive is owed. A run that finishes strikes out the account it is signed in as.
            owed_groups = set(await self._stored_list(OWED_GROUPS_KEY, "groups"))
            await self.sync_point.update_sync_point(OWED_GROUPS_KEY, {"groups": sorted(owed_groups | {str(self.box_user_id)})})
        await self._write_drive(user)

        await self._load_last_walk()
        self._scope = await self._located(self._scope)
        self._pending = await self._stored_pending()
        self._pending_saved = dict(self._pending)
        due = position is not None and self._walk_due()
        if due:
            self.logger.info("box_personal.walk.due", extra={"chosen_folders_moved": self._chosen_folders_moved()})
        owed = dict(self._pending)
        walked = position is None or due or not await self._read_changes(position)
        if walked:
            await self._walk_everything()
        else:
            await self._settle_owed(owed)
            await self._remove_groups(set())
        await self._save_held()
        if not self._scope.is_everything and not self._incomplete:
            # Applied once per change of the filter; a later run finds it applied and removes nothing. Held while a
            # chosen folder is missing, which the walk told the user.
            removal = await self.remove_records_outside_folder_scope(self._scope)
            if removal is not None and not removal.complete and not removal.held:
                self._note("Some items the folder filter leaves out could not be removed; the next sync tries again")
        self.logger.info("box_personal.sync.done", extra={
            "mode": "walk" if walked else "changes", "complete": not self._incomplete,
        })
        if self._incomplete:
            raise SyncIncompleteError("; ".join(self.run_state.problems))

    async def run_incremental_sync(self) -> None:
        """Every run reads the change stream when it can; this is the same run."""
        await self.run_sync()

    def full_sync_coverage(self) -> FullSyncCoverage:
        return FullSyncCoverage(complete=self._walked_all and not self._incomplete, read_failed=self._incomplete)

    def _note(self, problem: str) -> None:
        self._incomplete = True
        self.run_state.note(problem)

    async def _load_filters(self) -> None:
        """This run's filters. Ones that cannot be read stop the run (``FilterSettingsUnavailableError``): read as
        none, they would let in what they leave out."""
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, FILTERS_KEY, self.connector_id, self.logger, strict=True,
        )
        self._scope = self.folder_scope(self.sync_filters)
        self._file_filters = FileFilters.from_filters(self.sync_filters)

    async def _signed_in_user(self) -> dict[str, Any]:
        sent = self._sent_token()
        me = await self._call(WHO_IS_SIGNED_IN)
        if not me.success:
            raise RuntimeError(f"Box did not answer who is signed in (HTTP {me.status})")
        user = _as_dict(me.data)
        self.box_user_id = str(user.get("id") or "")
        if not self.box_user_id:
            raise RuntimeError("Box did not name the signed-in user")
        self._confirmed_token = sent
        return user

    async def _grant_creator(self, user: Mapping[str, Any]) -> None:
        """Let the connector's creator, and nobody else, reach the records.

        The Box login may be another PipesHub user's address; linking it would hand that person the whole account,
        so the Box user is saved as the connector's user only when the login is the creator's own. For the same reason
        the login is not registered as the connector's source account (``register_authenticated_source_user``), which
        gives an existing user with that address a relation to the app. The creator needs neither.
        """
        await self._load_creator_email()
        creator = (self.creator_email or "").lower()
        login = str(user.get("login") or "")
        if creator and login.lower() == creator:
            await self.data_entities_processor.on_new_app_users([AppUser(
                app_name=self.connector_name,
                connector_id=self.connector_id,
                source_user_id=str(user.get("id")),
                full_name=str(user.get("name") or login),
                email=login,
                is_active=True,
            )])
        await self.ensure_creator_user_app_relation()
        if creator:
            stored = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
            others = [u for u in stored if (u.email or "").lower() != creator]
            if others:
                self.logger.info("box_personal.users.unlinked", extra={"count": len(others)})
                await self.data_entities_processor.withdraw_app_user_access(self.connector_id, others)

    async def _write_drive(self, user: Mapping[str, Any]) -> None:
        await self.data_entities_processor.on_new_record_groups([(RecordGroup(
            id=str(uuid.uuid4()),
            name=f"Box - {user.get('login') or user.get('name') or self.box_user_id}",
            group_type=RecordGroupType.DRIVE.value,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            external_group_id=self.box_user_id,
            web_url="https://app.box.com/folder/0",
            inherit_permissions=True,
        ), [])])

    # ---- the change stream --------------------------------------------------------------------------------------

    async def _stored_position(self) -> str | None:
        """Where the change stream goes on from; None when there is none, or it is too old to trust."""
        data = await self.sync_point.read_sync_point(POSITION_KEY) or {}
        position, read_at, user_id = data.get("position"), data.get("read_at"), data.get("user_id")
        if user_id and str(user_id) != self.box_user_id:
            # Signed in again as another Box account: its stream says nothing about the records of the one before.
            self.logger.warning("box_personal.account.changed")
            self._previous_users.add(str(user_id))
            return None
        if not position:
            return None
        if not isinstance(read_at, int) or get_epoch_timestamp_in_ms() - read_at > STREAM_MAX_AGE_MS:
            self.logger.warning("box_personal.changes.position_too_old")
            return None
        return str(position)

    async def _save_position(self, position: str) -> None:
        await self.sync_point.update_sync_point(POSITION_KEY, {
            "position": position, "read_at": get_epoch_timestamp_in_ms(), "user_id": self.box_user_id,
        })

    async def _stored_pending(self) -> dict[str, str]:
        """What earlier runs owe another read, by id: "folder" or "file"."""
        return {
            **dict.fromkeys(await self._stored_list(PENDING_KEY, "files"), "file"),
            **dict.fromkeys(await self._stored_list(PENDING_KEY, "folders"), "folder"),
        }

    async def _stored_list(self, key: str, field_name: str) -> list[str]:
        data = await self.sync_point.read_sync_point(key) or {}
        return [str(v) for v in data.get(field_name) or [] if v]

    async def _load_last_walk(self) -> None:
        data = await self.sync_point.read_sync_point(WALK_KEY) or {}
        walked_at = data.get("walked_at")
        self._walked_at = walked_at if isinstance(walked_at, int) else None
        paths = data.get("paths")
        self._walked_paths = [str(p) for p in paths] if isinstance(paths, list) else None

    async def _save_last_walk(self) -> None:
        await self.sync_point.update_sync_point(WALK_KEY, {"walked_at": self._walked_at, "paths": self._walked_paths})

    def _chosen_paths(self) -> list[str]:
        """Each chosen folder with the folders above it, nearest first ("12/11"), or "12?" for one not found."""
        found = ["/".join((folder_id, *parents)) for folder_id, parents in self._scope.located]
        return sorted(found + [f"{folder_id}?" for folder_id in self._scope.missing])

    def _chosen_folders_moved(self) -> bool:
        return self._walked_paths != self._chosen_paths()

    def _walk_due(self) -> bool:
        if self._chosen_folders_moved():
            return True
        return self._walked_at is None or get_epoch_timestamp_in_ms() - self._walked_at >= FULL_WALK_EVERY_MS

    async def _save_held(self) -> None:
        """Keep what this run held back for the next one, which removes each item Box still refuses. Not when All Files
        was refused: those refusals were about the caller, and what an earlier run held stays owed as it was."""
        refusals = self._refusals
        if refusals.caller_ok is False or not (refusals.held or refusals.earlier):
            return
        await self.sync_point.update_sync_point(HELD_KEY, {"items": sorted(refusals.held)})

    async def _save_pending(self) -> None:
        """Keep what this run could not list or settle for the next one. Saved before the stream position that passes
        it, so a stop in between reads it again rather than forgetting it."""
        self._pending |= dict.fromkeys(self._unlisted, "folder")
        if self._pending == self._pending_saved:
            return
        await self.sync_point.update_sync_point(PENDING_KEY, {
            "folders": sorted(i for i, kind in self._pending.items() if kind == "folder"),
            "files": sorted(i for i, kind in self._pending.items() if kind != "folder"),
        })
        self._pending_saved = dict(self._pending)

    def _owe_unsettled(self) -> bool:
        """Leave the items this run could not settle to the next one, so one that Box cannot serve does not hold back
        every change after it. False when the changes must be read again instead: Box refused this connector's reads
        altogether, or too many items failed at once."""
        if self._refusals.caller_ok is False or len(self._unsettled) > MAX_OWED_ITEMS:
            return False
        self._pending |= self._unsettled
        return True

    async def _read_changes(self, position: str) -> bool:
        """Read the stream from ``position``. False when it cannot be read from there and everything must be walked
        again; True otherwise. The position moves past a page only once every item it names was settled or is owed
        another read (``PENDING_KEY``)."""
        for _ in range(MAX_EVENT_PAGES):
            response = await self._call(
                "events_get_events", stream_type="changes", stream_position=position, limit=EVENTS_PAGE,
            )
            if not response.success:
                if _position_refused(response):
                    self.logger.warning("box_personal.changes.position_refused", extra={"status": response.status})
                    return False
                self.logger.warning("box_personal.changes.read_failed", extra={"status": response.status})
                self._note("Box's list of changes could not be read; the next sync reads it again")
                return True
            data = _as_dict(response.data)
            events = [_as_dict(e) for e in data.get("entries") or []]
            next_position = str(data.get("next_stream_position") or position)
            touched: dict[str, str] = {}
            relist: set[str] = set()
            for event in events:
                event_type = event.get("event_type")
                if event_type in WALK_EVENTS:
                    # A group's shares came or went with no event per item: only a walk finds them.
                    self.logger.info("box_personal.changes.walk_needed", extra={"event_type": event_type})
                    return False
                if event_type in ITEM_EVENTS:
                    item_id, item_type = item_of_event(event)
                    if item_id and item_id != ROOT_ID:
                        touched[item_id] = item_type or "file"
                        if event_type not in SYNC_MARK_EVENTS:
                            relist.add(item_id)
            if not await self._settle(touched, relist=relist) and not self._owe_unsettled():
                return True
            await self._save_pending()
            await self._save_position(next_position)
            if not events or next_position == position:
                return True
            position = next_position
        return True

    async def _settle(self, items: Mapping[str, str], *, relist: Collection[str] = (), stored: bool = False) -> bool:
        """Read each item again and write, move or remove what is stored of it. ``relist``: folders listed again even
        when nothing about them changed. ``stored``: the items are stored records; one that went with a folder settled
        before it is passed over. False when one could not be settled: it is in ``_unsettled``."""
        settled = True
        for item_id, item_type in items.items():
            try:
                if stored and not await self._is_stored(item_id):
                    continue
                done = await self._settle_item(item_id, item_type, relist=item_id in relist)
            except (ReconnectRequiredError, RenewalUnavailableError, AccountChangedError):
                # No later call of this run can succeed.
                raise
            except Exception as e:
                error_class.log_skipped_failure(self.logger, "box_personal.item.settle_failed", e, include_error_text=False,
                                        item_id=item_id)
                self._note("Some Box items could not be read; the next sync tries again")
                done = False
            if done:
                self._unsettled.pop(item_id, None)
            else:
                self._unsettled[item_id] = item_type
                settled = False
        return settled

    async def _is_stored(self, item_id: str) -> bool:
        record = await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, item_id, raise_on_error=True,
        )
        return record is not None and is_live_record(record)

    async def _read_item(self, item_id: str, item_type: str) -> BoxResponse:
        if item_type == "folder":
            return await self._call("folders_get_folder_by_id", item_id, fields=item_fields())
        return await self._call("files_get_file_by_id", item_id, fields=item_fields())

    async def _settle_item(self, item_id: str, item_type: str, *, relist: bool = False) -> bool:
        response = await self._read_item(item_id, item_type)
        if response.success:
            entry = _as_dict(response.data)
            if not is_active(entry):
                return await self._remove(item_id)
            return await self._apply(entry, relist=relist)
        if _is_final_answer(response):
            # Deleted, in the trash, no longer shared with this user, or shared in a way that no longer lets them
            # read it: Box shows it to them no more. A folder goes with what is stored under it.
            return await self._remove(item_id, refused=response.status == 403)
        self.logger.warning("box_personal.item.read_failed",
                            extra={"item_id": item_id, "status": response.status, "code": response.code})
        self._note("Some Box items could not be read; the next sync tries again")
        return False

    async def _remove(self, item_id: str, *, refused: bool = False) -> bool:
        """Remove what is stored of an item, with what is under it. ``refused``: Box answered 403, which may be about
        the caller rather than the item, so the removal must pass ``_may_remove_refused``; False when it is held."""
        record = await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, item_id, raise_on_error=True,
        )
        if record is None:
            return True
        if (
            not is_live_record(record) and (refused or _kind(record) != "folder")
            and not await self.data_entities_processor.get_records_by_parent(self.connector_id, item_id)
        ):
            return True  # already in the trash. A folder's delete also takes what is live further below it
        if refused and not await self._may_remove_refused(record):
            return False
        result = await self.data_entities_processor.on_records_deleted_cascade(
            [record.id], self.connector_id, include_trashed_roots=True,
        ) or {}
        if not result.get("success", False) or result.get("failed_count"):
            self.logger.warning("box_personal.item.remove_failed", extra={"item_id": item_id})
            self._note("Some items deleted in Box could not be removed; the next sync tries again")
            return False
        self.logger.debug("box_personal.item.removed", extra={"item_id": item_id})
        return True

    async def _may_remove_refused(self, record: Record) -> bool:
        """Whether a removal a 403 asks for goes ahead. Box answers a token that may not read with the same item-level
        code as an item the user lost, so before the first such removal All Files is read once: refused too, every 403
        this run is about the caller and nothing is removed. Past ``MAX_REFUSED_REMOVALS`` records the rest are held,
        and the next run removes each Box still refuses then."""
        refusals = self._refusals
        if refusals.caller_ok is None:
            refusals.caller_ok = await self._reads_all_files()
        if not refusals.caller_ok:
            return False
        item_id = record.external_record_id
        if item_id in refusals.earlier:
            return True
        cost = 1
        if not refusals.held and record.mime_type == MimeTypes.FOLDER.value:
            cost += len(await self._stored_below({item_id}))
        if refusals.held or refusals.removed + cost > MAX_REFUSED_REMOVALS:
            if not refusals.held:
                self.logger.warning("box_personal.access.removals_held", extra={
                    "removed": refusals.removed, "cap": MAX_REFUSED_REMOVALS,
                })
                self._note("Box refused many items at once, so they were kept for now; the next sync removes those "
                           "Box still refuses")
            refusals.held.add(item_id)
            return False
        refusals.removed += cost
        return True

    async def _reads_all_files(self) -> bool:
        response = await self._call("folders_get_folder_by_id", ROOT_ID, fields=FOLDER_FIELDS)
        if response.success:
            return True
        self.logger.warning("box_personal.access.all_files_refused",
                            extra={"status": response.status, "code": response.code})
        self._note("Box refused this connector's reads, so nothing was removed. If this goes on, check the Box app's "
                   "access and sign in again")
        return False

    async def _apply(self, entry: dict[str, Any], *, relist: bool = False, asked: bool = False) -> bool:
        """Write one item read afresh where it now is, or remove what is stored of it when the filters leave it out.
        A folder that is new here, back from the trash, moved or renamed is walked: what it holds raised no event of its
        own. ``relist``: walk a folder even when nothing about it changed. The folder is written before what it holds,
        so a run stopped in between leaves one that looks unchanged and is not filled. ``asked``: see ``_record``; what
        surrounds the item is then left to the sync, as a reindex keeps no note of what it could not list."""
        item_id = str(entry.get("id"))
        place = place_of(entry)
        outcome = self._scope.outcome(place)
        if outcome is ScopeOutcome.UNKNOWN:
            return True
        parent = parent_of(entry)
        if (
            parent is not None and not asked and outcome.in_scope and self._file_filters.keeps(entry)
            and not await self._settle_folder_above(parent)
        ):
            return False
        existing = await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, item_id, raise_on_error=True,
        )
        # The lookup also answers a record in the trash. Writing it brings that record back, not what was under it.
        live = existing if existing is not None and is_live_record(existing) else None
        if outcome is ScopeOutcome.SKIP:
            if live is None or self._scope.missing:
                return True
            removal = await self.remove_records_found_outside(self._scope, [(live, place)])
            return removal.complete
        if not self._file_filters.keeps(entry):
            # A date Box did not give is no reason to remove what is stored, only not to add it.
            if live is None or self._file_filters.keeps(entry, undated=True):
                return True
            return await self._remove(item_id)
        record = self._record(entry, parent, existing, asked=asked)
        await self.data_entities_processor.on_new_records([(record, [])])
        if entry.get("type") != "folder":
            return True
        if (
            not relist and live is not None and not live.is_placeholder
            and live.parent_external_record_id == parent and live.record_name == record.record_name
        ):
            return True
        return await self._walk_subtree(item_id, (item_id, *place.parents))

    async def _settle_folder_above(self, folder_id: str) -> bool:
        """Settle the folder an item sits in when it is not stored as itself: never written, in the trash, or the
        stand-in the processor makes for the parent of a record written first. No event may ever name it, and until it
        is written the item sits under a folder nobody can open. False when Box could not answer for it."""
        stored = await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, folder_id, raise_on_error=True,
        )
        if stored is not None and not stored.is_placeholder and (
            is_live_record(stored) or stored.delete_source == DeleteSource.USER  # stays in the trash until restored
        ):
            return True
        if folder_id in self._unsettled:
            return False  # already failed this run
        if await self._settle_item(folder_id, "folder"):
            return True
        self._unsettled[folder_id] = "folder"
        return False

    def _record(
        self, entry: dict[str, Any], parent: str | None, existing: Record | None, *, asked: bool = False,
    ) -> Record:
        """``asked``: the user asked to index this item, so the switch that leaves files for them to index does not
        hold it back."""
        record = to_record(
            entry,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            org_id=self.data_entities_processor.org_id,
            drive_id=self.box_user_id or "",
            parent_id=parent,
            existing=existing,
        )
        if (
            self.indexing_filters and not asked
            and not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
        ):
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        return record

    # ---- the walk -----------------------------------------------------------------------------------------------

    async def _walk_everything(self) -> None:
        """Walk All Files, then remove what is stored that the walk did not meet and Box confirms is gone or out of
        the filters. The stream position is taken before the walk, so changes made during it come next run.

        A folder whose listing fails does not throw the walk away: the rest is written and swept, nothing stored under
        that folder is removed, the position is saved, and the next run lists the folder again (``PENDING_KEY``). The
        same goes for a few stored items that could not be settled. Only All Files itself failing, or Box refusing every
        read, leaves the run with nothing to save."""
        if self._walked_at is not None:
            # Until this walk ends, the next run walks too. One stopped half way may have written folders that lead to a
            # chosen one; if that moves away before the next run, no event names them.
            await self.sync_point.update_sync_point(WALK_KEY, {"walked_at": 0, "paths": []})
        anchor = await self._call("events_get_events", stream_type="changes", stream_position="now")
        if not anchor.success:
            self._note("Box's list of changes could not be read; the next sync walks Box again")
        seen: set[str] = set()
        self._unlisted, self._unsettled = set(), {}
        await self._walk(ROOT_ID, (), seen=seen)
        if ROOT_ID in self._unlisted:
            return
        swept = await self._sweep(seen, await self._stored_below(self._unlisted))
        # What this walk leaves owed replaces what earlier runs did: it met everything else.
        self._pending = {}
        if not swept and not self._owe_unsettled():
            return
        if self._scope.missing - self._chosen_unread:
            self._note("A folder chosen in the Folders filter was not found in Box, so what is in it is not synced. If "
                       "it was deleted or is no longer shared with you, remove it from the filter")
        self._walked_all = swept and not self._unlisted and not self._scope.missing
        position = _as_dict(anchor.data).get("next_stream_position") if anchor.success else None
        if position:
            await self._save_pending()
            await self._save_position(str(position))
            self._walked_at = get_epoch_timestamp_in_ms()
            self._walked_paths = self._chosen_paths()
            await self._save_last_walk()

    async def _walk(self, top: str, top_parents: tuple[str, ...], *, seen: set[str]) -> bool:
        """List ``top`` and every folder below it the filters keep, writing what they keep. ``top_parents``: the
        folders from ``top`` up, nearest first (none for All Files). False when a listing could not be read; each
        folder whose listing failed is in ``_unlisted``."""
        complete = True
        stack: list[tuple[str, tuple[str, ...]]] = [(top, top_parents)]
        while stack:
            folder_id, parents = stack.pop()
            marker: str | None = None
            while True:
                response = await self._call(
                    "folders_get_folder_items", folder_id, limit=WALK_PAGE, fields=item_fields(),
                    usemarker=True, marker=marker,
                )
                if not response.success:
                    if folder_id != ROOT_ID and _is_final_answer(response) and (folder_id != top or response.status == 403):
                        # Box will not show this user what the folder holds (403), or it went while walked (404): its
                        # listing in the folder above counted it as seen, so the sweep reads it, and what is stored
                        # under it, again.
                        seen.discard(folder_id)
                        break
                    self.logger.warning("box_personal.walk.list_failed",
                                        extra={"folder_id": folder_id, "status": response.status})
                    self._note("Some Box folders could not be listed; the next sync tries again")
                    self._unlisted.add(folder_id)
                    complete = False
                    break
                data = _as_dict(response.data)
                records = []
                for entry in (_as_dict(e) for e in data.get("entries") or []):
                    record = await self._walked(entry, folder_id, parents, stack, seen)
                    if record is not None:
                        records.append((record, []))
                        seen.add(record.external_record_id)
                if records:
                    await self.data_entities_processor.on_new_records(records)
                await asyncio.sleep(0)
                marker = data.get("next_marker") or None
                if not marker:
                    break
        return complete

    async def _walked(
        self, entry: dict[str, Any], folder_id: str, parents: tuple[str, ...], stack: list[tuple[str, tuple[str, ...]]],
        seen: set[str],
    ) -> Record | None:
        entry_type, item_id = entry.get("type"), str(entry.get("id") or "")
        if entry_type not in SYNCED_TYPES or not item_id:
            return None
        is_folder = entry_type == "folder"
        outcome = self._scope.outcome(Ancestry(item_id if is_folder else None, parents, True))
        if outcome in _LEFT_OUT:  # UNKNOWN: it leads to no chosen folder found; the run that finds one walks it
            if self._scope.missing:
                await self._meet_left_out(item_id, parents, is_folder=is_folder, seen=seen)
            return None
        if is_folder:
            stack.append((item_id, (item_id, *parents)))
        elif not self._file_filters.keeps(entry):
            return None
        existing = await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, item_id, raise_on_error=True,
        )
        return self._record(entry, None if folder_id == ROOT_ID else folder_id, existing)

    async def _meet_left_out(self, item_id: str, parents: tuple[str, ...], *, is_folder: bool, seen: set[str]) -> None:
        """While a chosen folder is missing, what the folder filter leaves out stays as it is stored for as long as Box
        shows it. Listing the stored folders tells that a page at a time, where the sweep would read every item on its
        own. What no listing shows, and what is in a folder that does not list, is left to the sweep."""
        seen.add(item_id)
        stack = [(item_id, (item_id, *parents))] if is_folder else []
        while stack:
            folder_id, above = stack.pop()
            if not await self._is_stored(folder_id):
                continue
            marker: str | None = None
            while True:
                response = await self._call(
                    "folders_get_folder_items", folder_id, limit=WALK_PAGE, fields=item_fields(),
                    usemarker=True, marker=marker,
                )
                if not response.success:
                    break
                data = _as_dict(response.data)
                for entry in (_as_dict(e) for e in data.get("entries") or []):
                    below_id, folder = str(entry.get("id") or ""), entry.get("type") == "folder"
                    if not below_id or self._scope.outcome(Ancestry(below_id if folder else None, above, True)) not in _LEFT_OUT:
                        continue  # a chosen folder that moved here since it was looked up: the sweep writes it
                    seen.add(below_id)
                    if folder:
                        stack.append((below_id, (below_id, *above)))
                marker = data.get("next_marker") or None
                if not marker:
                    break

    async def _walk_subtree(self, folder_id: str, parents: tuple[str, ...]) -> bool:
        """Walk one folder, then settle each record stored under it that the walk did not meet: gone, moved away, or
        no longer readable. A folder below whose listing failed is left to the next run, with what is stored under
        it. False when one of those records could not be settled."""
        seen: set[str] = set()
        # Without ``folder_id``: one that already failed this run is still a failure of this walk, and what is stored
        # under it is not read item by item.
        before = self._unlisted - {folder_id}
        await self._walk(folder_id, parents, seen=seen)
        failed = self._unlisted - before
        if folder_id in failed:
            return True
        held = await self._stored_below(failed)
        below = await self._stored_below({folder_id})
        unseen = {
            external_id: _kind(record) for external_id, record in below.items()
            if external_id not in seen and external_id not in held and external_id not in failed
        }
        return await self._settle(unseen, stored=True)

    async def _settle_owed(self, owed: Mapping[str, str]) -> None:
        """Read again what earlier runs could not: a folder is listed again, and once it lists in full, what Box no
        longer shows under it is removed. What fails again stays owed."""
        for item_id, item_type in sorted(owed.items()):
            self._unlisted.discard(item_id)
            if await self._settle({item_id: item_type}, relist={item_id}) and item_id not in self._unlisted:
                self._pending.pop(item_id, None)
        await self._save_pending()
        if owed:
            self.logger.info("box_personal.pending.read", extra={"count": len(owed), "left": len(self._pending)})

    async def _stored_below(self, folder_ids: set[str]) -> dict[str, Record]:
        """The records stored under these folders, at any depth, by external id (not the folders themselves)."""
        found: dict[str, Record] = {}
        level = sorted(folder_ids)
        while level:
            below: list[str] = []
            for parent in level:
                for record in await self.data_entities_processor.get_records_by_parent(self.connector_id, parent):
                    external_id = record.external_record_id
                    if external_id in found or external_id in folder_ids:
                        continue
                    found[external_id] = record
                    if record.mime_type == MimeTypes.FOLDER.value:
                        below.append(external_id)
            level = below
        return found

    async def _sweep(self, seen: set[str], held: Mapping[str, Record]) -> bool:
        """After a walk of All Files: each stored record of this connector it did not meet is read again and settled
        (removed once Box confirms it is gone, or written where it now is). ``held``: records under a folder the walk
        could not list, left alone. Every record of the connector is read, not only the signed-in account's: after a
        sign-in as another Box account, the earlier account's records go too, and then its drive. False when some could
        not be settled."""
        unseen: dict[str, tuple[str, str | None]] = {}
        earlier = set(self._previous_users)
        after: str | None = None
        while True:
            page = await self.data_entities_processor.get_records_by_status(
                connector_id=self.connector_id, status_filters=None, limit=_RECORDS_PAGE, after_key=after,
            )
            for record in page:
                if record.external_record_group_id:
                    earlier.add(record.external_record_group_id)
                if record.external_record_id not in seen and record.external_record_id not in held:
                    unseen[record.external_record_id] = (_kind(record), record.parent_external_record_id)
            if len(page) < _RECORDS_PAGE:
                break
            after = page[-1].id
        if unseen:
            self.logger.info("box_personal.sweep.unseen", extra={"count": len(unseen)})
        settled = await self._settle(_outermost_first(unseen), stored=True)
        await self._remove_groups(earlier)
        return settled

    async def _remove_groups(self, groups: set[str]) -> None:
        """Delete the drives of Box accounts this connector was signed in as before, and any an earlier run still owes
        (``OWED_GROUPS_KEY``). A drive goes only once no record is stored in it: deleting it takes its records with it,
        and one still there is one no run could settle yet (its folder does not list, a chosen folder is missing). That
        drive, and one whose delete fails, is owed to the next run, walk or not."""
        owed = set(await self._stored_list(OWED_GROUPS_KEY, "groups"))
        left: set[str] = set()
        for group in sorted((groups | owed) - {self.box_user_id or "", ""}):
            if await self.data_entities_processor.get_records_in_record_group(self.connector_id, group, 1):
                left.add(group)
            elif (
                await self.data_entities_processor.on_record_group_deleted(group, self.connector_id) is False
                # False also says it was not there: an earlier run deleted it and stopped before saving that.
                and await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, group)
            ):
                self.logger.warning("box_personal.account.previous_remove_failed")
                self._note("The drive of the Box account signed in before could not be removed; the next sync tries "
                           "again")
                left.add(group)
            else:
                self.logger.info("box_personal.account.previous_removed")
        if left != owed:
            await self.sync_point.update_sync_point(OWED_GROUPS_KEY, {"groups": sorted(left)})

    # ---- the folder filter --------------------------------------------------------------------------------------

    @classmethod
    def sync_filter_problems(cls, sync_values: dict[str, Any]) -> list[str]:
        return value_problems(sync_values)

    def folder_scope(self, sync_filters: FilterCollection | None) -> FolderIdScope:
        """The Folders filter, by folder ID; a pasted folder link counts as its ID."""
        chosen = sync_filters.get(SyncFilterKey.FOLDER_IDS) if sync_filters else None
        if chosen is None or chosen.is_empty():
            return FolderIdScope()
        ids = set()
        for value in chosen.as_list():
            if isinstance(value, str) and not value.strip():
                continue
            folder_id = box_folder_id(value)
            if folder_id is None:
                raise FilterSettingsUnavailableError("The saved Folders filter holds a value that is not a Box folder")
            ids.add(folder_id)
        return FolderIdScope(frozenset(ids), chosen.operator_value == FilterOperator.NOT_IN) if ids else FolderIdScope()

    async def _located(self, scope: FolderIdScope) -> FolderIdScope:
        """Under In, where each chosen folder is now. One Box does not show this user stays missing, so the filter
        removes nothing this run. One Box could not answer for is taken to be where the last walk found it."""
        if scope.exclude or scope.is_everything:
            return scope
        self._chosen_unread = set()
        found: dict[str, Ancestry | None] = {}
        known = {path.split("/")[0]: tuple(path.split("/")[1:]) for path in self._walked_paths or []}
        for folder_id in sorted(scope.folder_ids):
            response = await self._call("folders_get_folder_by_id", folder_id, fields=FOLDER_FIELDS)
            entry = _as_dict(response.data) if response.success else {}
            found[folder_id] = place_of(entry) if entry and is_active(entry) else None
            if not response.success and not _is_final_answer(response):
                self._note("A folder chosen in the Folders filter could not be read; the next sync tries again")
                self._chosen_unread.add(folder_id)
                if folder_id in known:
                    found[folder_id] = Ancestry(folder_id, known[folder_id])
        return scope.locate(found)

    async def folder_ancestry(self, records: Sequence[Record]) -> dict[str, Ancestry | None]:
        """Each stored record's place by the stored folders above it."""
        cache: dict[str, Record | None] = {}
        placed: dict[str, Ancestry | None] = {}
        for record in records:
            own = record.external_record_id if record.mime_type == MimeTypes.FOLDER.value else None
            parents: list[str] = []
            parent = record.parent_external_record_id
            complete = True
            for _ in range(_MAX_DEPTH):
                if not parent:
                    break
                parents.append(parent)
                if parent not in cache:
                    cache[parent] = await self.data_entities_processor.get_record_by_external_id(
                        self.connector_id, parent, raise_on_error=True,
                    )
                stored = cache[parent]
                if stored is None:
                    complete = False
                    break
                parent = stored.parent_external_record_id
            else:
                complete = False
            placed[record.id] = Ancestry(own, tuple(parents), complete)
        return placed

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: str | None = None,
        cursor: str | None = None,
    ) -> FilterOptionsResponse:
        if filter_key != SyncFilterKey.FOLDER_IDS.value:
            raise ValueError(f"Unsupported filter key: {filter_key}")
        with call_class(CallClass.INTERACTIVE):
            return await self._folder_options((search or "").strip(), max(page, 1), max(1, min(limit, SEARCH_PAGE)))

    async def _folder_options(self, text: str, page: int, limit: int) -> FilterOptionsResponse:
        typed, link = box_folder_id(text), shared_link_of(text)
        if link is not None:
            # Only names the folder. It is offered when this user has it in All Files, where the sync looks for it: one
            # that opens through the link alone would never be found.
            named = await self._call("shared_links_find_folder", link, fields="id")
            if not named.success and named.status not in (400, 403, 404):
                raise PickerCallFailed(named)
            typed = str(_as_dict(named.data).get("id") or "") if named.success else ""
        if typed is not None or is_link(text):
            option = None
            if typed:
                response = await self._call("folders_get_folder_by_id", typed, fields=FOLDER_FIELDS)
                if not response.success and response.status not in (403, 404):
                    raise PickerCallFailed(response)
                option = folder_option(_as_dict(response.data)) if response.success else None
            # A link to anything else (a file) offers nothing: searching for its words would offer unrelated folders.
            message = None if option else NOT_A_FOLDER_LINK if typed is None else NOT_FOUND
            return FilterOptionsResponse(success=True, options=[option] if option else [], page=1, limit=limit,
                                         has_more=False, message=message)
        offset = (page - 1) * limit
        if text:
            response = await self._call(
                "search_search_for_content", text, limit=limit, offset=offset, type="folder", fields=FOLDER_FIELDS,
            )
        else:
            response = await self._call("folders_get_folder_items", ROOT_ID, limit=limit, offset=offset,
                                        fields=FOLDER_FIELDS)
        if not response.success:
            raise PickerCallFailed(response)
        data = _as_dict(response.data)
        entries = [_as_dict(e) for e in data.get("entries") or []]
        options = [o for o in (folder_option(e) for e in entries) if o is not None]
        total = data.get("total_count")
        has_more = offset + len(entries) < total if isinstance(total, int) else len(entries) == limit
        if not text and any(e.get("type") != "folder" for e in entries):
            has_more = False  # Box lists folders before anything else, so every folder has been shown
        return FilterOptionsResponse(success=True, options=options, page=page, limit=limit, has_more=has_more)

    async def get_filter_option_labels(self, filter_key: str, values: list[str]) -> list[FilterOption] | None:
        if filter_key != SyncFilterKey.FOLDER_IDS.value:
            return None
        labels = []
        for value in values:
            folder_id = box_folder_id(value)
            if folder_id is None:
                continue
            with call_class(CallClass.INTERACTIVE):
                response = await self._call("folders_get_folder_by_id", folder_id, fields=FOLDER_FIELDS)
            if response.success:
                labels.append(FilterOption(id=folder_id, label=folder_label(_as_dict(response.data))))
        return labels

    # ---- content ------------------------------------------------------------------------------------------------

    async def get_signed_url(self, record: Record) -> str | None:
        """A short-lived download link. Box raises its errors here instead of answering them, so a 401 renews the
        token once and asks again."""
        if self.data_source is None or self.tokens is None:
            raise connector_not_ready(self.display_name)
        purpose = CallClass.BULK_INDEX if is_streaming_for_indexing() else CallClass.INTERACTIVE
        for attempt in range(2):
            sent = self._sent_token()
            try:
                with call_class(purpose):
                    response = await self.data_source.downloads_get_download_file_url(
                        file_id=record.external_record_id,
                    )
                break
            except GovernorRefusal as e:
                # Not sent to Box: at the cap, indexing waits and asks again.
                wait = BULK_CAP_RETRY_AFTER if isinstance(e, BudgetExhausted) else max(1, int(e.retry_after or 1))
                raise map_source_status(429, connector=self.display_name, retry_after=str(wait)) from e
            except Exception as e:
                status = getattr(getattr(e, "response_info", None), "status_code", None)
                if attempt == 0 and status == 401:
                    try:
                        await self.tokens.renew(sent)
                    except ReconnectRequiredError as refused:
                        raise map_source_status(401, connector=self.display_name) from refused
                    continue
                error_class.log_failure(self.logger, "box_personal.stream.url_failed", e, include_error_text=False,
                                        record_id=record.id, status=status)
                raise to_stream_error(e, connector=self.display_name) from e
        raise_for_stream_fetch(
            success=response.success, has_payload=bool(response.data), connector=self.display_name,
            message="Box gave no download link",
        )
        return str(response.data)

    async def stream_record(self, record: Record) -> StreamingResponse:
        """A file's bytes. A refused write fails it, even one a caller caught."""
        with self._read_only.operation():
            return await self._stream_record(record)

    async def _stream_record(self, record: Record) -> StreamingResponse:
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
                read_only=self._read_only,
            ),
            filename=record.record_name,
            mime_type=record.mime_type,
            fallback_filename=f"record_{record.id}",
        )

    async def reindex_records(self, records: list[Record]) -> None:
        """Read each record again. A file changed or moved at Box is written anew and indexed, whatever the indexing
        switches say: this is the user asking for it. One the sync filters now leave out, or Box no longer shows this
        user, is removed; the rest are queued for indexing as they are. One filed under the Box account signed in
        before is left to the next sync."""
        if not records:
            return
        if self.data_source is None:
            raise connector_not_ready(self.display_name)
        reindex = self._beside_sync()
        with self._read_only.operation():
            await reindex._reindex(records)
        if not self.box_user_id:
            self.box_user_id, self._confirmed_token = reindex.box_user_id, reindex._confirmed_token

    def _beside_sync(self) -> BoxPersonalConnector:
        """A copy for work that may run while a sync runs on this instance (a reindex): it shares the Box client, the
        token keeper and the store, and has its own filters, scope and run state, so neither changes what the other
        reads or reports."""
        other = copy.copy(self)
        other.run_state = SyncRunState()
        other._incomplete = False
        other._walked_all = False
        other._unlisted, other._unsettled, other._previous_users = set(), {}, set()
        other._pending, other._pending_saved = {}, {}
        other._run_user = None
        other._refusals = self._reindex_refusals
        return other

    async def _reindex(self, records: list[Record]) -> None:
        await self._load_filters()
        if not self.box_user_id:
            await self._signed_in_user()
        self._run_user = self.box_user_id
        self._scope = await self._located(self._scope)
        unchanged: list[Record] = []
        for record in records:
            if record.external_record_group_id and record.external_record_group_id != self.box_user_id:
                # That this account does not see it says nothing about the other: only a walk settles what it left.
                self.logger.warning("box_personal.reindex.earlier_account", extra={"record_id": record.id})
                continue
            response = await self._read_item(record.external_record_id, _kind(record))
            if not response.success:
                if _is_final_answer(response):
                    await self._remove(record.external_record_id, refused=response.status == 403)
                else:
                    self.logger.warning("box_personal.reindex.read_failed", extra={
                        "record_id": record.id, "status": response.status, "code": response.code,
                    })
                continue
            entry = _as_dict(response.data)
            if not is_active(entry):
                await self._remove(record.external_record_id)
            elif entry.get("type") != "folder" and (self._changed(entry, record) or not self._kept(entry)):
                await self._apply(entry, asked=True)
            else:
                # A folder has nothing to index, and what changed about it is the next sync's: a reindex keeps no note
                # of what it could not list.
                unchanged.append(record)
        if unchanged:
            await self.data_entities_processor.reindex_existing_records(unchanged)

    def _changed(self, entry: dict[str, Any], record: Record) -> bool:
        return (entry.get("name") != record.record_name
                or parent_of(entry) != record.parent_external_record_id
                or self._record(entry, None, record).external_revision_id != record.external_revision_id)

    def _kept(self, entry: dict[str, Any]) -> bool:
        """Whether the sync filters keep this item where Box now has it."""
        outcome = self._scope.outcome(place_of(entry))
        return outcome in (ScopeOutcome.KEEP, ScopeOutcome.PASS_THROUGH) and self._file_filters.keeps(entry)

    def handle_webhook_notification(self, notification: dict) -> None:
        """Box Personal registers no webhook; a notification only asks for a sync."""
        self.request_sync()

    async def cleanup(self) -> None:
        if self.governor is not None:
            try:
                await self.governor.flush()
            except Exception as e:
                error_class.log_failure(self.logger, "box_personal.governor.flush_failed", e, include_error_text=False)
        data_source, self.data_source = self.data_source, None
        if data_source is not None:
            data_source.close()
        self.box_client = None
        await self._release_thread_lease()

    @classmethod
    async def create_connector(
        cls,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        data_entities_processor: DataSourceEntitiesProcessor,
        **kwargs: object,
    ) -> BoxPersonalConnector:
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

