"""Zoom connector — all past user meetings with incremental sync via report APIs."""

import asyncio
import functools
import re
import urllib.parse
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from logging import Logger
from typing import Any, Optional
from uuid import uuid4

from fastapi import HTTPException  # pyright: ignore[reportMissingImports]
from fastapi.responses import StreamingResponse  # pyright: ignore[reportMissingImports]

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AppGroups,
    CollectionNames,
    Connectors,
    MimeTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.constants import IconPaths
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    IncompleteSyncError,
)
from app.connectors.core.base.connector.failure_notices import (
    NO_REFRESH_TOKEN,
    ReconnectRequiredError,
    SyncIncompleteError,
    SyncRunState,
    notify_init_failed,
    renew_access_token,
    reports_failed_sync,
)
from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    raise_for_stream_fetch,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
)
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
    OAuthScopeConfig,
)
from app.connectors.core.registry.connector_builder import (
    AuthField,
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
    FilterOptionsResponse,
    FilterType,
    load_connector_filters,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.base.sync_point.checkpoint_hold import hold_again, released
from app.connectors.sources.zoom.common.apps import ZoomApp
from app.connectors.sources.zoom.models import (
    ZoomMeetingDetail,
    ZoomMeetingReport,
    ZoomParticipant,
    ZoomRecordingDetail,
    ZoomUser,
)
from app.ee.permission_sync.zoom import ZoomPermissionsMixin
from app.models.blocks import (
    BlockGroup,
    BlocksContainer,
    DataFormat,
    GroupSubType,
    GroupType,
)
from app.models.entities import (
    AppUser,
    MeetingRecord,
    OriginTypes,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    SourcePerson,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.sources.client.zoom.zoom import ZoomClient, ZoomResponse
from app.sources.external.zoom.zoom import ZoomDataSource
from app.utils.error_class import log_skipped_part
from app.utils.text_fragments import SourceFormat, build_text_fragment_url
from app.utils.time_conversion import get_epoch_timestamp_in_ms, parse_timestamp

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ZOOM_PAGE_SIZE = 300
ZOOM_REPORT_SYNC_KEY_PREFIX = "zoom_report_last_sync"
ZOOM_REPORT_MAX_RANGE_DAYS = 30
ZOOM_REPORT_MAX_HISTORY_DAYS = 180
ZOOM_TRANSCRIPT_LISTING_URL = "https://zoom.us/recording/meeting/transcript"

_ZOOM_CODE_NO_AI_TRANSCRIPT = 3322
_ZOOM_CODES_MEETING_NOT_FOUND = {3001, 3301}
# "Can not access meeting a year ago", a 400 (https://developers.zoom.us/docs/api/meetings/).
_ZOOM_CODE_MEETING_TOO_OLD = 12702

# Maximum number of meetings processed concurrently within a single chunk.
# Kept conservative to stay under Zoom's Heavy-rate endpoint limits
# (GET /v2/report/meetings/{id}/participants is the bottleneck at ~10-20 req/s).
_MEETING_CONCURRENCY = 8

# Zoom's participant report comes some time after a meeting ends; until then "no such meeting" may only mean "not yet".
_PARTICIPANT_REPORT_DELAY = timedelta(hours=48)

# Stored meetings read per page when a full sync keeps those older than its report range.
_STORED_MEETINGS_PAGE = 500


class ZoomReadError(Exception):
    """A listing Zoom answered in a way that cannot be the whole list."""


class ZoomIncompleteSyncError(IncompleteSyncError, SyncIncompleteError):
    """The run reached its end but left part of Zoom unread; see full_sync_coverage. The runner still removes what
    the parts read in full saw gone (IncompleteSyncError), and the owner is told the run was incomplete
    (SyncIncompleteError)."""


def _page_items(data: object, key: str) -> Optional[list[Any]]:
    """The items of a listing's page, or None when the answer holds no such list: that is not an empty page."""
    items = data.get(key) if isinstance(data, dict) else None
    return items if isinstance(items, list) else None


def _next_page(data: dict[str, Any], seen: set[str], what: str) -> Optional[str]:
    """The next page's token. A token this listing already sent (A, B, A ...) would page for ever."""
    token = data.get("next_page_token") or None
    if token is not None:
        if token in seen:
            raise ZoomReadError(f"Zoom {what}: the page token came back")
        seen.add(token)
    return token

# ---------------------------------------------------------------------------
# ConnectorBuilder
# ---------------------------------------------------------------------------


_HTTP_STATUS_IN_MESSAGE = re.compile(r"status (\d{3})$")


class ZoomRefusedError(RuntimeError):
    """Zoom refused a read for good, which repeats every sync until the app's scopes or plan change."""


def _zoom_status(response: ZoomResponse) -> int | None:
    """Most list calls leave ``status_code`` unset and carry the status only in ``message``."""
    if isinstance(response.status_code, int):
        return response.status_code
    found = _HTTP_STATUS_IN_MESSAGE.search(response.message) if isinstance(response.message, str) else None
    return int(found.group(1)) if found else None


def _is_refusal(status: int | None) -> bool:
    return status is not None and 400 <= status < 500 and status not in (401, 408, 429)


def _no_longer_told(response: ZoomResponse) -> bool:
    """Whether Zoom answered that it has this meeting no more, which asking again does not change."""
    code = response.data.get("code") if isinstance(response.data, dict) else None
    return not response.success and (
        _zoom_status(response) == HttpStatusCode.NOT_FOUND.value or code == _ZOOM_CODE_MEETING_TOO_OLD
    )


@ConnectorBuilder("Zoom")\
    .in_group(AppGroups.ZOOM.value)\
    .with_description("Zoom")\
    .with_categories(["Video Conferencing", "Meetings"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="Zoom",
            authorize_url="https://zoom.us/oauth/authorize",
            token_url="https://zoom.us/oauth/token",
            redirect_uri="connectors/oauth/callback/Zoom",
            scopes=OAuthScopeConfig(
                personal_sync=[],
                team_sync=[
                    "user:read:list_users:admin",
                    "user:read:user:admin",
                    "report:read:user:admin",
                    "report:read:list_meeting_participants:admin",
                    "meeting:read:meeting:admin",
                    "cloud_recording:read:meeting_transcript:admin",
                    "cloud_recording:read:list_recording_files:admin",
                ],
                agent=[],
            ),
            fields=[
                AuthField(
                    name="clientId",
                    display_name="Client ID",
                    placeholder="OAuth Client ID",
                    description="OAuth Client ID from Zoom Marketplace",
                    field_type="TEXT",
                    max_length=256,
                ),
                AuthField(
                    name="clientSecret",
                    display_name="Client Secret",
                    placeholder="OAuth Client Secret",
                    description="OAuth Client Secret from Zoom Marketplace",
                    field_type="PASSWORD",
                    max_length=512,
                    is_secret=True,
                ),
            ],
            icon_path=IconPaths.connector_icon(Connectors.ZOOM.value),
            app_group=AppGroups.ZOOM.value,
            app_description="OAuth application for syncing Zoom users, meetings, and transcripts",
            app_categories=["Video Conferencing", "Meetings"],
        )
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.ZOOM.value))
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink(
            "Zoom OAuth App",
            "https://developers.zoom.us/docs/integrations/oauth/",
            "setup",
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(True)
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .add_filter_field(FilterField(
            name="meetings",
            display_name="Index Meeting Transcripts",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of Zoom AI Companion meeting transcripts",
            default_value=True,
        ))
    )\
    .build_decorator()
class ZoomConnector(ZoomPermissionsMixin, BaseConnector):
    """Zoom connector — syncs past meetings, AI Companion transcripts, and
    builds permissions from host, alt-hosts, participants, and invitees via OAuth."""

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
            ZoomApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
        self.connector_id = connector_id
        self.connector_name = Connectors.ZOOM
        self.external_client: Optional[ZoomClient] = None
        self.data_source: Optional[ZoomDataSource] = None

        org_id = self.data_entities_processor.org_id
        self.sync_point = SyncPoint(
            connector_id=self.connector_id,
            org_id=org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=data_store_provider,
        )
        self.sync_filters: Optional[FilterCollection] = None
        self.indexing_filters: Optional[FilterCollection] = None
        self.run_state = SyncRunState()
        self._user_list_refused = False
        # This sync's user listing. Zoom lists active users only, so it never proves anyone absent.
        self._user_listing: SourceUserListing | None = None
        # Set False when this sync left part of Zoom unread; see full_sync_coverage.
        self._read_everything = True
        # The listed users' addresses by Zoom user id, this run.
        self._user_emails: dict[str, str] = {}

    # ============================================================================
    # Initialization
    # ============================================================================

    async def init(self) -> bool:
        try:
            self.external_client = await ZoomClient.build_from_services(
                logger=self.logger,
                config_service=self.config_service,
                connector_instance_id=self.connector_id,
            )
            self.data_source = ZoomDataSource(self.external_client)
            self.logger.info("✅ Zoom connector initialised (OAuth).")
            return True
        except Exception as exc:
            self.logger.error("❌ Zoom connector init failed: %s", exc, exc_info=True)
            return False

    # ============================================================================
    # Core sync
    # ============================================================================

    async def on_background_init_failed(self, error: Optional[Exception]) -> None:
        await notify_init_failed(self, "Zoom", error)

    async def _register_authenticated_identity(self) -> None:
        """Record which source account this connector is authenticated as, so a creator whose
        PipesHub email differs still resolves that account's permissions for this connector."""
        # First: a read below that fails must not keep a link this sync's listing rules out.
        await self.drop_authenticator_link_if_listed(self._user_listing)
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.user("me")
        except Exception as e:
            self.logger.debug("Could not read the authenticated Zoom user: %s", e)
            return
        if not response.success or not isinstance(response.data, dict):
            self.logger.warning(
                "Zoom connector %s: could not read the authenticated Zoom user (%s: %s). If Zoom "
                "reports a missing scope, add user:read:user:admin to the Zoom app and "
                "re-authorize the connector",
                self.connector_id, response.message, response.data or response.error,
            )
            return
        email, source_user_id = response.data.get("email"), response.data.get("id")
        await self.register_authenticated_source_user(
            email.strip().lower() if isinstance(email, str) else None,
            source_user_id.strip() if isinstance(source_user_id, str) else None,
            listing=self._user_listing,
        )

    @reports_failed_sync("Zoom")
    async def run_sync(self) -> None:
        """Sync meetings — checkpoint-driven; handles both first run and incremental.

        Every user is attempted. A run that left part of Zoom unread ends as incomplete once the others are done."""
        self._read_everything = True
        self._user_list_refused = False
        if not self.data_source:
            await self.init()

        self._user_listing = None
        await self.drop_authenticator_link_if_listed()

        await self._load_filters()

        today = self._today()

        self.logger.info(
            "🚀 Zoom: per-user report sync up to %s", self._date_str(today)
        )

        users = await self._list_users()
        self.logger.info("👥 Zoom: %d active users found.", len(users))
        self._user_emails = {u.id.strip(): u.email.strip().lower() for u in users if u.id.strip() and u.email.strip()}
        if not users and self._user_list_refused:
            raise self._user_list_error()

        app_users = self._build_app_users(users)
        if app_users:
            await self.data_entities_processor.on_new_app_users(app_users)
            self.logger.info("👥 Zoom: synced %d app users", len(app_users))
            await self._note_accounts_gone(users)
        await self._register_authenticated_identity()

        self.progress.set_units("user", 0, len(users))
        refused = 0
        for zoom_user in users:
            try:
                await self._sync_meetings_for_user(zoom_user, today)
            except ReconnectRequiredError:
                raise
            except Exception as exc:
                refused += isinstance(exc, ZoomRefusedError)
                log_skipped_part(
                    self.logger, exc, "❌ Zoom: error syncing user %s: %s", zoom_user.id or "unknown", exc
                )
                self._read_everything = False
                continue
            finally:
                self.progress.advance_units("user")

        if users and refused == len(users):
            self.run_state.note(
                "Zoom refused every user's meeting report. Add the scope report:read:user:admin to the Zoom app "
                "(reports need a paid Zoom plan) and reconnect the connector."
            )
            raise ZoomIncompleteSyncError("Zoom refused the meeting reports of every user")
        if self._user_list_refused:
            raise self._user_list_error()
        if not self._read_everything:
            raise ZoomIncompleteSyncError(
                "Zoom sync incomplete: some users or meetings could not be read; see the errors above"
            )
        self.logger.info("✅ Zoom: sync complete.")

    async def _note_accounts_gone(self, users: list[ZoomUser]) -> None:
        """Before the meetings are read, note the linked accounts a whole user list leaves out, so that a meeting their
        address joins afterwards under another Zoom account is granted to it. A failure is tried again next sync."""
        if self._user_listing is None or self._user_listing.is_cut:
            return
        try:
            await self.data_entities_processor.source_accounts(self.connector_id).note_unlisted(
                (u.id.strip(), u.email.strip()) for u in users)
        except Exception as exc:
            log_skipped_part(self.logger, exc, "Zoom: could not note the accounts missing from the user list: %s", exc)
            self._read_everything = False

    def _user_list_error(self) -> ZoomIncompleteSyncError:
        self.run_state.note(
            "Zoom refused the list of users. Add the scope user:read:list_users:admin to the Zoom app and "
            "reconnect the connector with a Zoom admin account."
        )
        return ZoomIncompleteSyncError("Zoom refused the list of users")

    def _token_in_use(self) -> str | None:
        client = self.external_client
        return client.get_client().get_token() if client is not None else None

    async def _renew_or_reject(self, sent_with: str | None) -> None:
        """After a 401 for the token ``sent_with``: return with a new access token in use, or raise when there
        is none to get."""
        # Signed in again, or renewed by the background refresh or another call, since the call was sent.
        if self._token_in_use() != sent_with:
            return
        await self._get_fresh_datasource()
        if self._token_in_use() != sent_with:
            return
        why = await renew_access_token(self)
        if why is not None:
            raise self._reject(why, sent_with if why == NO_REFRESH_TOKEN else None)
        await self._get_fresh_datasource()

    def _reject(self, why: str, unrefreshable_token: str | None = None) -> ReconnectRequiredError:
        self.logger.warning(
            "Zoom rejected the connector's credentials (HTTP 401) and they cannot be renewed (%s). The token was "
            "revoked, expired or is wrong, or its app was removed. The sync stops until the connector is reconnected.",
            why,
        )
        return self.run_state.reject(
            f"Zoom rejected this connector's sign-in ({why}). It may have been revoked or expired, or the Zoom app "
            "may have been removed. Syncing stopped and nothing was removed. Reconnect it in the connector's "
            "settings; if that fails, check the app in the Zoom Marketplace.",
            unrefreshable_token=unrefreshable_token,
        )

    async def _signed_in(self, call: Callable[[], Awaitable[ZoomResponse]]) -> ZoomResponse:
        """``call``'s answer, sent again with a renewed token after a 401; raises when Zoom refuses that too."""
        sent_with = self._token_in_use()
        response = await call()
        if response.success or _zoom_status(response) != HttpStatusCode.UNAUTHORIZED.value:
            return self._noting_rate_limit(response)
        await self._renew_or_reject(sent_with)
        sent_with = self._token_in_use()
        response = await call()
        if not response.success and _zoom_status(response) == HttpStatusCode.UNAUTHORIZED.value:
            if self._token_in_use() != sent_with:
                return response  # refused a token replaced meanwhile; the next call uses the new one
            raise self._reject("also after a token refresh")
        return self._noting_rate_limit(response)

    def _noting_rate_limit(self, response: ZoomResponse) -> ZoomResponse:
        if _zoom_status(response) == HttpStatusCode.TOO_MANY_REQUESTS.value:
            # The next run reads what the limit cut off: nobody has anything to fix.
            self.run_state.rate_limited = True
        return response
    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync that left part of Zoom unread unlinks nothing it did not write."""
        return FullSyncCoverage(complete=self._read_everything)

    async def run_incremental_sync(self) -> None:
        """Incremental sync — delegates to run_sync which handles checkpoint logic."""
        self.logger.info("🔄 Zoom: starting incremental sync for connector %s", self.connector_id)
        await self.run_sync()
        self.logger.info("✅ Zoom: incremental sync completed.")

    async def _sync_meetings_for_user(
        self,
        zoom_user: ZoomUser,
        today: date,
    ) -> None:
        """Fetch meetings in 30-day chunks, build permissions, persist records."""
        user_id = zoom_user.id
        host_email = zoom_user.email.strip().lower()

        group, group_perms = self._build_record_group(zoom_user)
        await self.data_entities_processor.on_new_record_groups([(group, group_perms)])
        record_group_id = group.id

        last_sync = await self._get_user_meeting_sync_point(user_id)
        chunks = self._calculate_sync_chunks(
            user_created_at=zoom_user.created_at,
            last_sync_date=last_sync,
            today=today,
        )
        self.logger.debug(
            "Zoom user %s: last_sync=%s, chunks=%d",
            user_id,
            self._date_str(last_sync) if last_sync else "None",
            len(chunks),
        )

        read_from = date.fromisoformat(chunks[0][0]) if chunks else today
        listed: set[str] = set()
        sem = asyncio.Semaphore(_MEETING_CONCURRENCY)
        failed: list[str] = []

        for from_str, to_str in chunks:
            raw_meetings = await self._list_report_meetings(user_id, from_str, to_str)
            listed.update(m.uuid.strip() for m in raw_meetings)

            results = await asyncio.gather(
                *[
                    self._process_one_meeting(sem, m, host_email, record_group_id, user_id, failed=failed)
                    for m in raw_meetings
                ],
                return_exceptions=True,
            )

            if any(isinstance(r, BaseException) for r in results):
                self._read_everything = False
                failed.extend(type(r).__name__ for r in results if isinstance(r, BaseException))
            chunk_records: list[tuple[Record, list[Permission]]] = [
                r for r in results  # type: ignore[misc]
                if r is not None and not isinstance(r, BaseException)
            ]

            # Flush each chunk immediately — bounds memory and ensures partial
            # progress is persisted even if a later chunk fails.
            if chunk_records:
                await self.data_entities_processor.on_new_records(chunk_records)
                self.logger.debug(
                    "Zoom user %s: flushed %d records for chunk %s–%s",
                    user_id, len(chunk_records), from_str, to_str,
                )

        if self.data_entities_processor.full_sync_running(self.connector_id):
            await self._keep_meetings_before(user_id, host_email, read_from, listed)
        await self._update_user_meeting_sync_point(user_id, today - timedelta(days=1), held=bool(failed))

    async def _keep_meetings_before(self, user_id: str, host_email: str, read_from: date, listed: set[str]) -> None:
        """Note kept the user's stored meetings that started before what this full sync lists.

        Zoom's report API lists one month per call and only within the last six months
        (ZOOM_REPORT_MAX_HISTORY_DAYS), so an older meeting is unread, not gone: it stays as stored.
        The report's from/to dates may be in the account's timezone, so the first day read is kept too:
        a meeting on it may not have been listed. Those in ``listed`` were, and were read there.

        While a licence access limit is on, Zoom is asked who took part in each (``_settle_old_meeting``): no report
        lists it again, so nothing else could confirm its grants. One Zoom did not answer for keeps them unconfirmed.
        """
        cut = datetime.combine(read_from + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        cut_ms = int(cut.timestamp() * 1000)
        processor = self.data_entities_processor
        settle = await self._settles_stored_grants()
        sem = asyncio.Semaphore(_MEETING_CONCURRENCY)
        after: Optional[str] = None
        while True:
            page = await processor.get_records_in_record_group(
                self.connector_id, user_id, _STORED_MEETINGS_PAGE, after
            )
            old = [
                r for r in page
                if isinstance(r.source_created_at, int) and r.source_created_at < cut_ms
                and r.external_record_id not in listed
            ]
            settled = await asyncio.gather(
                *(self._settle_old_meeting(sem, r, host_email, user_id) for r in old)
            ) if settle else [False] * len(old)
            confirmed = [r.id for r, ok in zip(old, settled, strict=True) if ok]
            processor.note_kept_records(self.connector_id, [r.id for r, ok in zip(old, settled, strict=True) if not ok])
            processor.note_kept_records(self.connector_id, confirmed, access_read=True)
            processor.note_records_grants_read(self.connector_id, confirmed)
            if len(page) < _STORED_MEETINGS_PAGE:
                break
            after = page[-1].id

    @staticmethod
    def _report_is_due(end_time: str) -> bool:
        ended = ZoomConnector._zoom_iso_to_ms(end_time)
        return ended is not None and ended <= get_epoch_timestamp_in_ms() - _PARTICIPANT_REPORT_DELAY.total_seconds() * 1000

    async def _settles_stored_grants(self) -> bool:
        """Whether this run is a full sync that can lift the connector's licence access limit."""
        processor = self.data_entities_processor
        return (
            processor.full_sync_running(self.connector_id)
            and bool(await processor.get_access_limit(self.connector_id))
            and not await processor.skips_permission_writes(self.connector_id)
        )

    async def _settle_old_meeting(
        self, sem: asyncio.Semaphore, record: Record, host_email: str, host_user_id: str
    ) -> bool:
        """Replace an old meeting's grants by its host and those Zoom says took part, and say whether that was done.

        Its invitees and alternative hosts cannot be asked for: Zoom gives them by meeting number, and a number names
        its latest meeting. Once Zoom tells nothing about the meeting any more, the host alone keeps it, and later full
        syncs need no call for it. After a rate limit the rest waits for the next full sync."""
        processor = self.data_entities_processor
        async with sem:
            if self.run_state.rate_limited:
                return False
            try:
                holders = await processor.get_users_with_permission_to_node(
                    record.id, CollectionNames.RECORDS.value, raise_on_error=True
                )
                if {(h.email or "").lower() for h in holders} == {host_email}:
                    # The lookup above names users only; someone invited without an account is among the persons here.
                    persons, group_roles = await processor.get_roles_on_record(record.id)
                    if not group_roles and set(persons) <= {host_email}:
                        return True
                perms, grants_read = await self._build_meeting_permissions(
                    meeting_detail=None,
                    encoded_uuid=self._encode_uuid(record.external_record_id),
                    host_email=host_email,
                    host_user_id=host_user_id,
                    may_be_gone=True,
                )
                if not grants_read:
                    return False
                await processor.replace_record_grants(record, perms)
                return True
            except Exception as exc:
                log_skipped_part(
                    self.logger, exc, "Zoom: could not check who took part in the stored meeting %s: %s",
                    record.external_record_id, exc,
                )
                return False

    # ============================================================================
    # Utilities
    # ============================================================================

    @staticmethod
    def _date_str(d: date) -> str:
        return d.strftime("%Y-%m-%d")

    @staticmethod
    def _parse_date(s: str) -> date:
        return date.fromisoformat(s)

    @staticmethod
    def _today() -> date:
        return datetime.now(tz=timezone.utc).date()

    @staticmethod
    def _calculate_sync_chunks(
        user_created_at: Optional[str],
        last_sync_date: Optional[date],
        today: date,
    ) -> list[tuple[str, str]]:
        """Split the sync window into <=30-day chunks.

        Initial sync:  start = max(user.created_at, today - 180 days)
        Incremental:   start = last_sync_date - 1 day  (safety overlap), never before today - 180 days: Zoom
                       refuses a report that reaches past six months, so an older checkpoint would fail every run.
        """
        six_months_ago = today - timedelta(days=ZOOM_REPORT_MAX_HISTORY_DAYS)

        if last_sync_date:
            start = max(last_sync_date - timedelta(days=1), six_months_ago)
        else:
            if user_created_at:
                try:
                    user_date = datetime.fromisoformat(user_created_at).date()
                except ValueError:
                    user_date = six_months_ago
            else:
                user_date = six_months_ago
            start = max(user_date, six_months_ago)

        if start >= today:
            return []

        chunks: list[tuple[str, str]] = []
        current = start
        while current < today:
            chunk_end = min(current + timedelta(days=ZOOM_REPORT_MAX_RANGE_DAYS), today)
            chunks.append((current.isoformat(), chunk_end.isoformat()))
            current = chunk_end
        return chunks

    @staticmethod
    def _encode_uuid(meeting_uuid: str) -> str:
        """URL-encode meeting UUID for Zoom API paths.

        Zoom requires **double** percent-encoding when the UUID starts with ``/``
        or contains ``//``.  Otherwise a **single** encode suffices.
        """
        if meeting_uuid.startswith("/") or "//" in meeting_uuid:
            return urllib.parse.quote(
                urllib.parse.quote(meeting_uuid, safe=""), safe=""
            )
        return urllib.parse.quote(meeting_uuid, safe="")

    async def _get_fresh_datasource(self) -> ZoomDataSource:
        """Return ZoomDataSource with an always-fresh OAuth access token.

        The background token-refresh service writes new tokens into the config
        store.  This method re-reads ``credentials.access_token`` from the config
        store on every call and patches the client's Authorization header if the
        token has changed — identical to the Jira connector pattern.
        """
        if not self.external_client:
            raise connector_not_ready(self.display_name)
        if self.data_source is None:
            raise connector_not_ready(self.display_name)

        config = await self.config_service.get_config(
            f"/services/connectors/{self.connector_id}/config"
        )
        if not config:
            raise connector_not_ready(self.display_name)

        fresh_token: str = (config.get("credentials") or {}).get("access_token") or ""
        if not fresh_token:
            raise connector_not_ready(self.display_name)

        internal = self.external_client.get_client()
        if internal.get_token() != fresh_token:
            self.logger.debug("🔄 Zoom: updating client with refreshed access token")
            internal.set_token(fresh_token)

        return self.data_source

    async def _load_filters(self) -> None:
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, "zoom", self.connector_id, self.logger
        )

    # ============================================================================
    # Checkpoint (per Zoom user id)
    # ============================================================================

    def _user_report_sync_key(self, zoom_user_id: str) -> str:
        return f"{ZOOM_REPORT_SYNC_KEY_PREFIX}/{zoom_user_id}"

    async def _get_user_meeting_sync_point(self, zoom_user_id: str) -> Optional[date]:
        data = await self.sync_point.read_sync_point(
            self._user_report_sync_key(zoom_user_id)
        )
        raw = data.get("last_sync_date")
        if raw:
            try:
                return self._parse_date(raw)
            except ValueError:
                pass
        return None

    async def _update_user_meeting_sync_point(self, zoom_user_id: str, d: date, *, held: bool = False) -> None:
        """``held``: a meeting in the window could not be stored. The next incremental window starts a day before the
        saved date, so moving it would leave that meeting for a full sync; it stays for a few runs, which read the
        meeting again, then moves on so one meeting cannot hold the user's meetings back for good."""
        key = self._user_report_sync_key(zoom_user_id)
        stored = await self.sync_point.read_sync_point(key) or {}
        if held and (hold := hold_again(stored)) is not None:
            self.logger.warning("Zoom user %s: a meeting could not be stored; its meetings are read again next run",
                                zoom_user_id)
            await self.sync_point.update_sync_point(key, {"last_sync_date": stored.get("last_sync_date"), **hold})
            return
        await self.sync_point.update_sync_point(key, {"last_sync_date": self._date_str(d), **released(stored)})

    # ============================================================================
    # API wrappers
    # ============================================================================

    async def _list_users(self) -> list[ZoomUser]:
        """GET /v2/users?status=active — paginated. A page that cannot be read marks this sync incomplete."""
        datasource = await self._get_fresh_datasource()
        all_users: list[ZoomUser] = []
        next_page_token: Optional[str] = None
        seen_tokens: set[str] = set()
        listing = self._user_listing = SourceUserListing(includes_inactive=False)
        while True:
            resp = await self._signed_in(functools.partial(
                datasource.users,
                status="active",
                page_size=ZOOM_PAGE_SIZE,
                next_page_token=next_page_token,
            ))
            items = _page_items(resp.data, "users") if resp.success else None
            if items is None:
                self.logger.warning("Zoom: users() failed — %s", resp.message)
                listing.cut(f"users() failed: {resp.message}")
                self._user_list_refused = _is_refusal(_zoom_status(resp))
                self._read_everything = False
                break
            try:
                next_page_token = _next_page(resp.data, seen_tokens, "user list")  # type: ignore[arg-type]
            except ZoomReadError as exc:
                self.logger.warning("%s", exc)
                listing.cut(str(exc))
                self._read_everything = False
                break
            page = [ZoomUser.model_validate(u) for u in items]
            for user in page:
                listing.add_row(user.email or None, user.id or None)
            all_users.extend(page)
            if not next_page_token:
                listing.finish()
                break
        if not all_users:
            # The account that authorized the app is always active, so a list with no one in it is not Zoom's answer.
            self._read_everything = False
        return all_users

    async def _list_report_meetings(
        self, user_id: str, from_str: Optional[str], to_str: str
    ) -> list[ZoomMeetingReport]:
        """GET /v2/report/users/{userId}/meetings — paginated."""
        datasource = await self._get_fresh_datasource()
        meetings: list[ZoomMeetingReport] = []
        next_page_token: Optional[str] = None
        seen_tokens: set[str] = set()
        while True:
            res = await self._signed_in(functools.partial(
                datasource.report_meetings,
                userId=user_id,
                from_=from_str,
                to=to_str,
                page_size=ZOOM_PAGE_SIZE,
                next_page_token=next_page_token,
            ))
            if not res.success:
                zoom_code = res.data.get("code") if isinstance(res.data, dict) else None
                zoom_message = res.data.get("message") if isinstance(res.data, dict) else None
                self.logger.warning(
                    "Zoom: report_meetings(%s, %s–%s) failed "
                    "(http=%s, zoom_code=%s, zoom_message=%s)",
                    user_id, from_str, to_str, res.message, zoom_code, zoom_message,
                )
                # A partial list would let the user's checkpoint move past the lost meetings.
                failure = ZoomRefusedError if _is_refusal(_zoom_status(res)) else RuntimeError
                raise failure(
                    f"Zoom report_meetings({user_id}, {from_str}–{to_str}) failed: "
                    f"http={res.message}, zoom_code={zoom_code}"
                )
            page = _page_items(res.data, "meetings")
            if page is None:
                # A 2xx without a meeting list is not an empty month; ending here would drop the rest.
                raise RuntimeError(
                    f"Zoom report_meetings({user_id}, {from_str}–{to_str}) returned no body or no meeting list: "
                    f"http={res.message}"
                )
            meetings.extend(ZoomMeetingReport.model_validate(m) for m in page)
            next_page_token = _next_page(res.data, seen_tokens, "meeting report")  # type: ignore[arg-type]
            if not next_page_token:
                break
        return meetings

    async def _list_meeting_participants(
        self,
        encoded_uuid: str,
        raise_on_error: bool = False,
        read_so_far: Optional[list[ZoomParticipant]] = None,
        *,
        may_be_gone: bool = False,
    ) -> list[ZoomParticipant]:
        """GET /v2/report/meetings/{uuid}/participants — paginated.

        Sync builds permissions best-effort and must not abort on one bad
        meeting, so failures stop pagination silently unless *raise_on_error*.
        Pages are collected into *read_so_far* when given, so a caller still
        has the pages read before a raise. With *may_be_gone*, a meeting Zoom
        no longer tells anything about has no participants, and that is no failure.
        """
        datasource = await self._get_fresh_datasource()
        participants: list[ZoomParticipant] = [] if read_so_far is None else read_so_far
        next_page_token: Optional[str] = None
        seen_tokens: set[str] = set()
        while True:
            res = await datasource.report_meeting_participants(
                meetingId=encoded_uuid,
                page_size=ZOOM_PAGE_SIZE,
                next_page_token=next_page_token,
            )
            if may_be_gone:
                if next_page_token is None and _no_longer_told(res):
                    return participants
                self._noting_rate_limit(res)
            page = _page_items(res.data, "participants") if res.success else None
            if page is None:
                if raise_on_error:
                    # A 2xx without a participant list is a failed read too, not the end of the list.
                    message = (
                        res.message or res.error
                        if not res.success
                        else "Zoom returned a participants page with no participant list"
                    )
                    self.logger.warning(
                        "Zoom: participants call failed for %s — %s", encoded_uuid, message,
                    )
                    raise_for_stream_fetch(
                        success=False,
                        has_payload=False,
                        connector=self.display_name,
                        status=res.status_code,
                        message=message,
                    )
                break
            participants.extend(ZoomParticipant.model_validate(p) for p in page)
            next_page_token = _next_page(res.data, seen_tokens, f"participants of {encoded_uuid}")  # type: ignore[arg-type]
            if not next_page_token:
                break
        return participants

    async def _get_meeting_detail(self, meeting_id: str) -> Optional[ZoomMeetingDetail]:
        """GET /v2/meetings/{meetingId} — returns full meeting object or None.

        While a full sync settles the stored grants (``_settles_stored_grants``), a meeting Zoom no longer has reads as
        one without alternative hosts or invitees: it answers the same every time, so they could never be confirmed."""
        try:
            datasource = await self._get_fresh_datasource()
            resp = await datasource.meeting(meeting_id)
            if resp.success and isinstance(resp.data, dict):
                return ZoomMeetingDetail.model_validate(resp.data)
            if _no_longer_told(resp) and await self._settles_stored_grants():
                return ZoomMeetingDetail()
            self.logger.debug(
                "Zoom: meeting detail for %s unavailable — %s", meeting_id, resp.message
            )
            return None
        except Exception as exc:
            self.logger.debug("Zoom: could not fetch meeting detail for %s: %s", meeting_id, exc)
            return None

    async def _fetch_transcript(self, meeting_uuid: str) -> Optional[str]:
        """Fetch AI Companion transcript for a past meeting.

        Returns None only when Zoom itself says there is nothing to fetch (the
        3322 / meeting-not-found body codes). Every other failure raises, so an
        expired token is not served to the caller as an empty transcript.
        """
        datasource = await self._get_fresh_datasource()
        raw_uuid = str(meeting_uuid or "").strip()
        if not raw_uuid:
            return None
        encoded = self._encode_uuid(raw_uuid)

        try:
            meta_resp = await datasource.meeting_transcript_metadata(encoded)

            if not meta_resp.success:
                zoom_code = (
                    meta_resp.data.get("code")  # type: ignore[union-attr]
                    if isinstance(meta_resp.data, dict)
                    else None
                )
                if zoom_code == _ZOOM_CODE_NO_AI_TRANSCRIPT:
                    self.logger.debug(
                        "Zoom: no AI transcript for %s (code 3322)", meeting_uuid
                    )
                    return None
                if zoom_code in _ZOOM_CODES_MEETING_NOT_FOUND:
                    self.logger.debug(
                        "Zoom: meeting not found/expired for %s (code %s)", meeting_uuid, zoom_code
                    )
                    return None
                self.logger.warning(
                    "Zoom: transcript metadata call failed for %s "
                    "(zoom_code=%s, message=%s)",
                    meeting_uuid, zoom_code, meta_resp.message,
                )
                raise_for_stream_fetch(
                    success=False,
                    has_payload=False,
                    connector=self.display_name,
                    status=meta_resp.status_code,
                    message=meta_resp.message or meta_resp.error,
                )

            if not isinstance(meta_resp.data, dict):
                return None

            download_url = meta_resp.data.get("download_url")
            if not download_url:
                self.logger.warning(
                    "Zoom: transcript metadata has no download_url for %s", meeting_uuid
                )
                return None

            dl_resp = await datasource.meeting_transcript_download(str(download_url))
            if not dl_resp.success:
                self.logger.warning(
                    "Zoom: transcript download failed for %s — %s", meeting_uuid, dl_resp.message
                )
                raise_for_stream_fetch(
                    success=False,
                    has_payload=False,
                    connector=self.display_name,
                    status=dl_resp.status_code,
                    message=dl_resp.message or dl_resp.error,
                )

            text = (
                dl_resp.data.get("transcript_text")  # type: ignore[union-attr]
                if isinstance(dl_resp.data, dict)
                else None
            )
            return str(text) if text else None

        except HTTPException:
            raise
        except Exception as exc:
            self.logger.error(
                "❌ Zoom: transcript fetch failed for %s: %s", meeting_uuid, exc,
                exc_info=True,
            )
            raise to_stream_error(exc, connector=self.display_name) from exc

    # ============================================================================
    # Meeting concurrency helper
    # ============================================================================

    async def _process_one_meeting(
        self,
        sem: asyncio.Semaphore,
        meeting_obj: ZoomMeetingReport,
        host_email: str,
        record_group_id: Optional[str],
        host_user_id: str = "",
        *,
        failed: list[str] | None = None,
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch detail + permissions for a single meeting under the shared semaphore.

        Returns (Record, permissions) on success, or None if the meeting should be
        skipped (missing UUID) or if an error occurs (already logged, and its uuid
        added to ``failed``).
        """
        meeting_uuid = meeting_obj.uuid.strip()
        if not meeting_uuid:
            return None

        async with sem:
            try:
                encoded_uuid = self._encode_uuid(meeting_uuid)
                meeting_id = str(meeting_obj.id) if meeting_obj.id is not None else ""
                meeting_detail = (
                    await self._get_meeting_detail(meeting_id) if meeting_id else None
                )

                # Fetch cloud recording share URL for this meeting.
                # Falls through silently on any error (scope not granted, no recording, etc.)
                # By the instance's UUID: a meeting number names its latest instance.
                recording_url = ""
                if meeting_id:
                    try:
                        ds = await self._get_fresh_datasource()
                        rec_resp = await ds.recording_get(encoded_uuid)
                        if rec_resp.success and rec_resp.data:
                            recording = ZoomRecordingDetail.model_validate(rec_resp.data)
                            recording_url = recording.share_url
                    except Exception as rec_exc:
                        self.logger.warning(
                            "Zoom: recording fetch failed for %s: %s", meeting_id, rec_exc
                        )

                rec = self._build_meeting_record(
                    meeting_obj=meeting_obj,
                    meeting_uuid=meeting_uuid,
                    meeting_detail=meeting_detail,
                    host_email=host_email,
                    record_group_id=record_group_id,
                    recording_url=recording_url,
                    host_user_id=host_user_id,
                )
                perms, grants_read = await self._build_meeting_permissions(
                    meeting_detail=meeting_detail,
                    encoded_uuid=encoded_uuid,
                    host_email=host_email,
                    host_user_id=host_user_id,
                    may_be_gone=self._report_is_due(meeting_obj.end_time) and await self._settles_stored_grants(),
                )
                if not grants_read or meeting_detail is None:
                    # Only some of the meeting's grants were read, so add them and
                    # keep the stored ones rather than replace them with fewer.
                    rec.adds_permissions = True
                return (rec, perms)
            except Exception as exc:
                log_skipped_part(
                    self.logger, exc, "❌ Zoom: failed to process meeting %s: %s", meeting_uuid, exc,
                )
                self._read_everything = False
                if failed is not None:
                    failed.append(meeting_uuid)
                return None

    # ============================================================================
    # Record / permission builders
    # ============================================================================

    @staticmethod
    def _zoom_iso_to_ms(raw: Optional[str]) -> Optional[int]:
        """Parse Zoom datetime fields (e.g. ``2026-03-26T09:53:35Z``) to epoch ms."""
        if not raw or not isinstance(raw, str) or not raw.strip():
            return None
        try:
            return parse_timestamp(raw.strip())
        except Exception:
            return None

    def _build_app_users(self, zoom_users: list[ZoomUser]) -> list[AppUser]:
        """Map Zoom directory users to AppUser."""
        org_id = self.data_entities_processor.org_id
        now_ms = get_epoch_timestamp_in_ms()
        out: list[AppUser] = []
        for u in zoom_users:
            user_id = u.id.strip()
            if not user_id:
                continue
            email = u.email.strip().lower()
            if not email:
                self.logger.debug(
                    "Zoom: skipping app user without email (user id=%s)", user_id
                )
                continue
            display = u.display_name.strip()
            full_name = display or f"{u.first_name} {u.last_name}".strip() or email

            created_ms = (
                self._zoom_iso_to_ms(u.created_at)
                or self._zoom_iso_to_ms(u.user_created_at)
                or now_ms
            )
            updated_ms = self._zoom_iso_to_ms(u.last_login_time) or created_ms

            out.append(
                AppUser(
                    app_name=Connectors.ZOOM,
                    connector_id=self.connector_id,
                    source_user_id=user_id,
                    org_id=org_id,
                    email=email,
                    full_name=full_name,
                    is_active=True,
                    created_at=created_ms,
                    updated_at=updated_ms,
                    source_created_at=created_ms,
                    source_updated_at=updated_ms,
                )
            )
        return out

    def _build_record_group(
        self, zoom_user: ZoomUser
    ) -> tuple[RecordGroup, list[Permission]]:
        user_id = zoom_user.id
        email = zoom_user.email.strip().lower()
        display_name = f"{zoom_user.first_name} {zoom_user.last_name}".strip() or email

        now_ms = get_epoch_timestamp_in_ms()
        group = RecordGroup(
            id=str(uuid4()),
            org_id=self.data_entities_processor.org_id,
            name=display_name,
            external_group_id=user_id,
            connector_name=Connectors.ZOOM,
            connector_id=self.connector_id,
            group_type=RecordGroupType.USER_GROUP,
            inherit_permissions=False,
            created_at=now_ms,
            updated_at=now_ms,
        )
        perms: list[Permission] = []
        if email:
            # By the Zoom user id users are listed with, so the account holding a re-used address gets its own group.
            perms.append(Permission(
                email=email,
                external_id=user_id or None,
                type=PermissionType.OWNER,
                entity_type=EntityType.USER,
            ))
        return group, perms

    def _build_meeting_record(
        self,
        meeting_obj: ZoomMeetingReport,
        meeting_uuid: str,
        meeting_detail: Optional[ZoomMeetingDetail],
        host_email: str,
        record_group_id: Optional[str],
        recording_url: str = "",
        host_user_id: str = "",
    ) -> MeetingRecord:
        topic = meeting_obj.topic.strip()
        # Zoom's report items name no host: a user's report lists the meetings that user hosts.
        host_id = meeting_obj.host_id or host_user_id
        start_time = meeting_obj.start_time
        end_time = meeting_obj.end_time
        duration_minutes = meeting_obj.duration
        meeting_type = meeting_obj.type

        source_ts: Optional[int] = None
        if start_time:
            try:
                dt = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
                source_ts = int(dt.timestamp() * 1000)
            except ValueError:
                pass

        revision_id = f"{start_time}|{end_time}|{topic}"

        display_name = f"{topic} ({start_time})" if start_time else topic

        # Transcript listing page with #:~:text= fragment so the browser scrolls to and
        # highlights the specific meeting row when the user clicks through from search results.
        weburl = build_text_fragment_url(
            ZOOM_TRANSCRIPT_LISTING_URL, topic, SourceFormat.PLAIN
        )

        now_ms = get_epoch_timestamp_in_ms()
        record = MeetingRecord(
            id=str(uuid4()),
            org_id=self.data_entities_processor.org_id,
            record_name=display_name,
            record_type=RecordType.MEETING,
            external_record_id=meeting_uuid,
            external_revision_id=revision_id,
            external_record_group_id=host_id or None,
            record_group_id=record_group_id,
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.ZOOM,
            connector_id=self.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            weburl=weburl,
            inherit_permissions=False,
            source_created_at=source_ts,
            source_updated_at=source_ts,
            created_at=now_ms,
            updated_at=now_ms,
            host_email=host_email,
            host_id=host_id,
            meeting_type=meeting_type,
            duration_minutes=duration_minutes,
            start_time=start_time,
            end_time=end_time,
            recording_url=recording_url or None,
            owners=[SourcePerson(source_id=host_id or None, email=host_email or None)],
            preview_renderable=False,
            is_dependent_node=False,
            parent_node_id=None,
        )

        if self.indexing_filters and not self.indexing_filters.is_enabled("meetings"):
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

        return record

    # ============================================================================
    # stream_record
    # ============================================================================

    async def stream_record(
        self,
        record: Record,
        user_id: Optional[str] = None,
        convertTo: Optional[str] = None,
    ) -> StreamingResponse:

        if not self.data_source:
            raise connector_not_ready(self.display_name)

        transcript = ""
        participants_md = ""

        if record.external_record_id:
            meeting_uuid = record.external_record_id
            transcript = await self._fetch_transcript(meeting_uuid) or ""

            encoded = self._encode_uuid(meeting_uuid)
            participants = await self._list_meeting_participants(
                encoded, raise_on_error=True
            )
            participants_md = self._build_participants_markdown(participants)

        block_groups = [
            BlockGroup(
                id=str(uuid4()),
                index=0,
                name="Transcript",
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.CONTENT,
                description="AI Companion transcript for the meeting",
                source_group_id=record.external_record_id,
                format=DataFormat.MARKDOWN,
                weburl=record.weburl or "",
                requires_processing=True,
                data=transcript,
            ),
            BlockGroup(
                id=str(uuid4()),
                index=1,
                name="Participants",
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.CONTENT,
                description="Meeting participants with attendance duration and timing",
                source_group_id=record.external_record_id,
                format=DataFormat.MARKDOWN,
                weburl=record.weburl or "",
                requires_processing=True,
                data=participants_md,
            ),
        ]

        container = BlocksContainer(block_groups=block_groups, blocks=[])
        payload = container.model_dump_json().encode("utf-8")
        return StreamingResponse(iter([payload]), media_type=MimeTypes.BLOCKS.value)

    @staticmethod
    def _table_cell(text: str) -> str:
        """Text for one markdown table cell: a line break or a pipe would end it, and so would a pipe after a
        backslash, which would then escape the backslash instead. A backtick is escaped too, so no code span keeps
        the doubled backslashes as written."""
        return " ".join(text.split()).replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`")

    @staticmethod
    def _build_participants_markdown(participants: list[ZoomParticipant]) -> str:
        """Render a participant list as a markdown table.

        Columns: Name | Email | Duration (min) | Joined | Left
        """
        if not participants:
            return ""

        rows = [
            "| Name | Email | Duration (min) | Joined | Left |",
            "| --- | --- | --- | --- | --- |",
        ]
        for p in participants:
            name = ZoomConnector._table_cell(p.name) or "—"
            email = ZoomConnector._table_cell(p.user_email) or "—"
            duration_min = round(p.duration / 60, 1)
            join_time = (p.join_time or "—").replace("T", " ").replace("Z", " UTC")
            leave_time = (p.leave_time or "—").replace("T", " ").replace("Z", " UTC")
            rows.append(
                f"| {name} | {email} | {duration_min} | {join_time} | {leave_time} |"
            )
        return "\n".join(rows)

    # ============================================================================
    # Abstract method implementations
    # ============================================================================

    async def test_connection_and_access(self) -> bool:
        """Validate credentials by fetching at least one active user."""
        try:
            if not self.data_source:
                await self.init()
            datasource = await self._get_fresh_datasource()
            resp = await datasource.users(
                status="active", page_size=1
            )
            if resp.success:
                self.logger.info("✅ Zoom connection test successful")
                return True
            self.logger.error("❌ Zoom connection test failed: %s", resp.message)
            return False
        except Exception as exc:
            if is_source_outage(exc):
                raise
            self.logger.error("❌ Zoom connection test failed: %s", exc, exc_info=True)
            return False

    def get_signed_url(self, record: Record) -> Optional[str]:
        return None

    def handle_webhook_notification(self, notification: dict[str, Any]) -> None:
        pass

    async def cleanup(self) -> None:
        try:
            self.logger.info("Cleaning up Zoom connector resources")
            if self.external_client:
                try:
                    internal = self.external_client.get_client()
                    if internal and hasattr(internal, "close"):
                        await internal.close()
                        self.logger.debug("Closed Zoom HTTP client connection")
                except Exception as exc:
                    self.logger.debug(
                        "Error closing Zoom client (may be expected during shutdown): %s", exc
                    )
                finally:
                    self.external_client = None
            self.data_source = None
            self.logger.info("Zoom connector cleanup completed")
        except Exception as exc:
            self.logger.warning("Error during Zoom cleanup: %s", exc)

    async def reindex_records(self, record_results: list[Record]) -> None:
        """Reindex Zoom meeting records.

        Transcript text is fetched live in ``stream_record``, not refreshed here.
        Publishes ``reindexRecord`` events only.
        """
        try:
            if not record_results:
                return

            self.logger.debug("Starting reindex for %d Zoom records", len(record_results))

            reindexable: list[Record] = []
            skipped_count = 0

            for record in record_results:
                if isinstance(record, MeetingRecord):
                    reindexable.append(record)
                else:
                    self.logger.warning(
                        "⚠️ Record %s (%s) is not a MeetingRecord (%s), skipping reindex",
                        record.id, record.record_type, type(record).__name__,
                    )
                    skipped_count += 1

            if reindexable:
                try:
                    await self.data_entities_processor.reindex_existing_records(
                        reindexable
                    )
                    self.logger.debug(
                        "Published reindex events for %d Zoom meeting records", len(reindexable)
                    )
                except NotImplementedError as e:
                    self.logger.warning(
                        "Cannot reindex records - to_kafka_record not implemented: %s", e
                    )

            if skipped_count:
                self.logger.warning(
                    "⚠️ Skipped reindex for %d records not usable as MeetingRecord", skipped_count
                )

        except Exception as e:
            self.logger.error("❌ Error during Zoom reindex: %s", e, exc_info=True)
            raise

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> FilterOptionsResponse:
        return FilterOptionsResponse(options=[], has_more=False)

    # ============================================================================
    # Factory
    # ============================================================================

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
    ) -> "ZoomConnector":
        """Factory method — creates the connector instance without calling init().

        init() is called lazily inside run_sync() and test_connection_and_access().
        """
        return cls(
            logger=logger,
            data_entities_processor=data_entities_processor,
            data_store_provider=data_store_provider,
            config_service=config_service,
            connector_id=connector_id,
            scope=scope,
            created_by=created_by,
        )
