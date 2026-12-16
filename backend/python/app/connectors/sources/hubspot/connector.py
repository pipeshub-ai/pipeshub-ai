"""HubSpot personal connector: the creator's CRM objects, activities, products and files."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from datetime import datetime, timezone
from http import HTTPStatus
from logging import Logger
from typing import Any

from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AppGroups,
    Connectors,
    MimeTypes,
    PermissionModel,
)
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    map_source_status,
    not_found_at_source,
)
from app.connectors.core.base.sync_point.sync_point import (
    FailedItems,
    SyncDataPointType,
    SyncPoint,
)
from app.connectors.core.base.token_service.startup_service import startup_service
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO, IconPaths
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
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterOptionsResponse,
    FilterType,
    load_connector_filters,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.hubspot.common.apps import HubSpotApp
from app.connectors.sources.hubspot.mapping import (
    ACCESS_PROPERTIES,
    FILES_GROUP_ID,
    LINKED_PROPERTIES,
    OBJECT_SPECS,
    SPECS_BY_NAME,
    SPECS_BY_TYPE_ID,
    Directory,
    Me,
    ObjectSpec,
    access_filters,
    build_file_record,
    build_record,
    build_record_group,
    external_id,
    is_mine,
    render_markdown,
    sees_all,
    to_ms,
)
from app.models.blocks import (
    BlockGroup,
    BlocksContainer,
    DataFormat,
    GroupSubType,
    GroupType,
)
from app.models.entities import Record, RecordGroupType, RecordType
from app.services.notification.types import NotificationSeverity, NotificationType
from app.sources.client.hubspot.hubspot import HubSpotClient, HubSpotResponse
from app.sources.external.hubspot.hubspot import HubSpotDataSource
from app.utils.streaming import create_stream_record_response, stream_content
from app.utils.time_conversion import get_epoch_timestamp_in_ms

PAGE_SIZE = 100
# HubSpot's search stops at 10,000 results per query; restart from the last time seen before that.
SEARCH_RESULT_CAP = 10_000
# Search and the archive listing show a change a few seconds after it is made.
INDEX_LAG_MS = 5 * 60 * 1000
SDK_THREADS = 4
FILES_SYNC_KEY = "files"
# Who the last complete sync read for. A change (team, owner, Super Admin) that does not
# touch the records themselves makes the next sync re-read everything and drop what is no longer theirs.
IDENTITY_SYNC_KEY = "identity"
HUBSPOT_SCOPES = [
    "oauth",
    "crm.objects.deals.read",
    "crm.objects.contacts.read",
    "crm.objects.companies.read",
    "crm.objects.owners.read",
    "crm.objects.tickets.read",
    "crm.objects.line_items.read",
    "crm.objects.products.read",
    "sales-email-read",
    "files.read",
    "settings.users.read",
    "settings.users.teams.read",
]
# One cheap read per scope. HubSpot's 403 only sometimes names the missing scope, so the probe names it.
SCOPE_PROBES = (
    ("settings.users.read", "list_users", (), {"limit": 1}),
    ("settings.users.teams.read", "list_teams", (), {}),
    ("crm.objects.owners.read", "list_owners", (), {"limit": 1}),
    ("crm.objects.deals.read", "list_objects", ("deals",), {"limit": 1}),
    ("crm.objects.tickets.read", "list_objects", ("tickets",), {"limit": 1}),
    ("crm.objects.contacts.read", "list_objects", ("contacts",), {"limit": 1}),
    ("crm.objects.companies.read", "list_objects", ("companies",), {"limit": 1}),
    ("crm.objects.products.read", "list_objects", ("products",), {"limit": 1}),
    ("crm.objects.line_items.read", "list_objects", ("line_items",), {"limit": 1}),
    ("sales-email-read", "list_objects", ("emails",), {"limit": 1}),
    ("files.read", "search_files", (), {"limit": 1}),
)
CONFIG_PATH = "/services/connectors/{connector_id}/config"


class HubSpotApiError(Exception):
    """A call HubSpot refused, or that never reached it. The message is HubSpot's own reason."""

    def __init__(self, operation: str, response: HubSpotResponse) -> None:
        super().__init__(f"{operation} failed: {response.error}")
        self.response = response


class HubSpotAuthError(HubSpotApiError):
    pass


class HubSpotQuotaError(HubSpotApiError):
    pass


def _next_after(data: Mapping[str, Any]) -> str | None:
    return ((data.get("paging") or {}).get("next") or {}).get("after")


def _repeat_safe_next(data: Mapping[str, Any], current: str | None, operation: str) -> str | None:
    """The next cursor; a cursor HubSpot repeats would page the same results forever."""
    after = _next_after(data)
    if after is not None and after == current:
        raise RuntimeError(f"HubSpot repeated the page cursor while {operation}")
    return after


def _with_index_filters(builder: Any) -> Any:  # noqa: ANN401 - the registry's builder type is private
    for spec in OBJECT_SPECS:
        builder = builder.add_filter_field(FilterField(
            name=spec.name, display_name=f"Index {spec.group_name}", filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING, default_value=True,
        ))
    return builder


@ConnectorBuilder("HubSpot")\
    .in_group(AppGroups.HUBSPOT.value)\
    .with_description("Sync deals, tickets, contacts, companies, products, activities and files from HubSpot")\
    .with_categories(["CRM", "Sales"])\
    .with_scopes([ConnectorScope.PERSONAL.value])\
    .with_permission_model(PermissionModel.APP_LEVEL)\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="HubSpot",
            authorize_url="https://app.hubspot.com/oauth/authorize",
            token_url="https://api.hubapi.com/oauth/v1/token",
            redirect_uri="connectors/oauth/callback/HubSpot",
            scopes=OAuthScopeConfig(personal_sync=HUBSPOT_SCOPES, team_sync=[], agent=[]),
            fields=[CommonFields.client_id("HubSpot"), CommonFields.client_secret("HubSpot")],
            icon_path=IconPaths.connector_icon(Connectors.HUBSPOT.value),
            app_group=AppGroups.HUBSPOT.value,
            app_description="HubSpot project-based app (OAuth) for syncing HubSpot CRM records",
            app_categories=["CRM", "Sales"],
            documentation_links=[DocumentationLink(
                "HubSpot project-based apps (OAuth)", "https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/oauth/working-with-oauth", "setup",
            )],
        ),
        AuthBuilder.type(AuthType.API_TOKEN).fields([
            AuthField(
                name="apiToken",
                display_name="Service key",
                placeholder="pat-...",
                description="A HubSpot service key with the read scopes listed in the docs",
                field_type="PASSWORD",
                required=True,
                max_length=2000,
                is_secret=True,
            ),
        ]),
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .with_resilience_config(rate_limit=9.0, max_retries=4, max_delay=60.0)\
    .configure(lambda builder: _with_index_filters(builder)
        .with_icon(IconPaths.connector_icon(Connectors.HUBSPOT.value))
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink(
            "HubSpot service keys", "https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/account-service-keys", "setup",
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(False)
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .add_filter_field(FilterField(name="files", display_name="Index Files", filter_type=FilterType.BOOLEAN,
                                      category=FilterCategory.INDEXING, default_value=True))
    )\
    .build_decorator()
class HubSpotConnector(BaseConnector):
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
            HubSpotApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
        self.connector_name = Connectors.HUBSPOT
        self._client: HubSpotClient | None = None
        self._data_source: HubSpotDataSource | None = None
        self._directory: Directory | None = None
        self._me: Me | None = None
        self._coverage_complete = True
        self.sync_filters: FilterCollection | None = None
        self.indexing_filters: FilterCollection | None = None
        self.records_sync_point = SyncPoint(
            connector_id=connector_id,
            org_id=data_entities_processor.org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=data_store_provider,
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
        data_entities_processor: DataSourceEntitiesProcessor,
        **kwargs: object,
    ) -> "HubSpotConnector":
        return cls(logger, data_entities_processor, data_store_provider, config_service, connector_id, scope, created_by)

    # ---- client ----

    async def init(self) -> bool:
        try:
            await self._rebuild_client()
        except ValueError as e:
            self.logger.error("HubSpot connector %s could not start: %s", self.connector_id, e)
            raise ConnectorInitError(f"{self.display_name} could not start: {e}. Check its sign-in settings.") from e
        return True

    async def _rebuild_client(self) -> None:
        """Read the token from config again: OAuth tokens last 30 minutes and are refreshed in the background."""
        self._client = await HubSpotClient.build_from_services(self.logger, self.config_service, self.connector_id)
        self._data_source = HubSpotDataSource(self._client, executor=self._thread_lease(SDK_THREADS))

    async def _refresh_after_unauthorized(self) -> bool:
        """After a 401: adopt a token stored since the call, else refresh with the one held before it."""
        client = self._client
        if client is None or client.auth_type != "OAUTH":
            return False
        held_access, held_refresh = client.get_client().access_token, client.refresh_token
        try:
            config = await self.config_service.get_config(
                CONFIG_PATH.format(connector_id=self.connector_id), use_cache=False
            )
            stored = ((config or {}).get("credentials") or {}).get("access_token")
            if not stored or stored == held_access:
                refresh_service = startup_service.get_token_refresh_service()
                if not held_refresh or not refresh_service:
                    self.logger.error("HubSpot returned 401 and there is no refresh token or refresh service")
                    return False
                await refresh_service.refresh_now(self.connector_id, self.connector_name.value, held_refresh)
            await self._rebuild_client()
        except Exception:
            self.logger.exception("Refreshing the HubSpot token after a 401 failed")
            return False
        self.logger.info("Refreshed the HubSpot access token after a 401")
        return True

    async def _api(self, operation: str, method: str, *args: object, **kwargs: object) -> Any:  # noqa: ANN401 - shape depends on the endpoint
        """One HubSpot call under the connector's rate limit. A refusal raises with HubSpot's reason."""
        if self._data_source is None:
            await self.init()
        policy = self.resilience
        refreshed, attempt = False, 0
        while True:
            if policy is not None:
                await policy.acquire()
            response: HubSpotResponse = await getattr(self._data_source, method)(*args, **kwargs)
            if response.success:
                return response.data
            if response.status_code == 401 and not refreshed and await self._refresh_after_unauthorized():
                refreshed = True
                continue
            throttled = response.status_code == 429 and response.policy_name != "DAILY"
            if throttled and policy is not None and attempt < policy.max_retries:
                delay = policy.note_retry(attempt, response.retry_after)
                attempt += 1
                self.logger.warning("HubSpot throttled %s: %s; retrying in %.1fs", operation, response.error, delay)
                await asyncio.sleep(delay)
                continue
            if response.status_code == 401:
                raise HubSpotAuthError(operation, response)
            if response.status_code == 429:
                raise HubSpotQuotaError(operation, response)
            raise HubSpotApiError(operation, response)

    async def _pages(self, operation: str, method: str, *args: object, **kwargs: object) -> AsyncIterator[list[dict[str, Any]]]:
        after = None
        while True:
            data = await self._api(operation, method, *args, after=after, **kwargs)
            yield list(data.get("results") or [])
            after = _repeat_safe_next(data, after, operation)
            if not after:
                return

    # ---- sync ----

    async def run_sync(self) -> None:
        self._coverage_complete = True
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, "hubspot", self.connector_id, self.logger
        )
        try:
            await self._rebuild_client()
            directory = await self._read_directory()
            me = await self._find_me(directory)
            await self.ensure_creator_user_app_relation()
            await self.withdraw_app_users_except_creator()
            self._directory, self._me = directory, me
            saved = await self.records_sync_point.read_sync_point(IDENTITY_SYNC_KEY)
            # The stored sync point carries timestamps of its own: compare only the identity's fields.
            reread = bool(saved) and {k: saved.get(k) for k in me.fingerprint()} != me.fingerprint()
            if reread:
                # Matches no identity: a re-read cut short is done again in full, whatever the next fingerprint.
                await self.records_sync_point.update_sync_point(IDENTITY_SYNC_KEY, {"reread_pending": True})
            if not me.super_admin:
                # Before any CRM work that can stop the sync: a demoted Super Admin loses files first.
                await self._revoke_files()
            await self._sync_record_groups(directory)
            refused = []
            for spec in OBJECT_SPECS:
                try:
                    await self._sync_object_type(spec, directory, me, reread=reread)
                except HubSpotApiError as e:
                    # A connection made before a type was added lacks its scope; the other types still sync.
                    if isinstance(e, (HubSpotAuthError, HubSpotQuotaError)) or e.response.status_code != HTTPStatus.FORBIDDEN:
                        raise
                    self.logger.warning("HubSpot connector %s skipped %s: %s", self.connector_id, spec.name, e)
                    self._coverage_complete = False
                    refused.append(spec.group_name)
            if me.super_admin:
                await self._sync_files(directory, reread=reread)
            if self._coverage_complete:
                await self.records_sync_point.update_sync_point(IDENTITY_SYNC_KEY, me.fingerprint())
            if refused:
                await self.notify(
                    NotificationType.CONNECTOR_SYNC_ERROR,
                    NotificationSeverity.WARNING,
                    self._notification_title("some data was not synced"),
                    f"HubSpot refused {self.display_name} access to {', '.join(refused)}. Sign in again, or give the "
                    f"service key the scopes {', '.join(s for s in HUBSPOT_SCOPES if s != 'oauth')}.",
                )
        except ConnectorInitError as e:
            self.logger.error("HubSpot sync for connector %s stopped: its HubSpot user could not be resolved", self.connector_id)
            await self.notify(
                NotificationType.CONNECTOR_SYNC_ERROR,
                NotificationSeverity.ERROR,
                self._notification_title("sync stopped"),
                f"{e} Nothing was synced.",
            )
            raise
        except HubSpotAuthError as e:
            self.logger.error("HubSpot sync for connector %s stopped: %s", self.connector_id, e)
            await self.notify(
                NotificationType.CONNECTOR_AUTH_ERROR,
                NotificationSeverity.ERROR,
                self._notification_title("sign-in failed"),
                f"HubSpot rejected the credentials of {self.display_name}: {e.response.error}. Sign in again or replace the token.",
            )
            raise
        except HubSpotQuotaError as e:
            self.logger.error("HubSpot sync for connector %s stopped at the rate limit: %s", self.connector_id, e)
            await self.notify(
                NotificationType.CONNECTOR_SYNC_ERROR,
                NotificationSeverity.WARNING,
                self._notification_title("rate limit reached"),
                f"HubSpot's API limit stopped the sync of {self.display_name}: {e.response.error}. It resumes on the next run.",
            )
            raise

    async def run_incremental_sync(self) -> None:
        await self.run_sync()

    def full_sync_coverage(self) -> FullSyncCoverage:
        return FullSyncCoverage(complete=self._coverage_complete)

    async def _read_directory(self) -> Directory:
        """The account's link address, owners and pipeline labels: what a record's text and links need."""
        account = await self._api("read account details", "get_account_details")
        directory = Directory(
            portal_id=str(account.get("portalId")),
            ui_domain=str(account.get("uiDomain") or "app.hubspot.com"),
        )
        async for page in self._pages("list owners", "list_owners", limit=PAGE_SIZE):
            for owner in page:
                name = " ".join(p for p in (owner.get("first_name"), owner.get("last_name")) if p)
                directory.owners[str(owner["id"])] = {
                    "user_id": str(owner["user_id"]) if owner.get("user_id") else None,
                    "email": owner.get("email"),
                    "name": name or None,
                }
        for object_type in ("deals", "tickets"):
            try:
                data = await self._api(f"list {object_type} pipelines", "list_pipelines", object_type)
            except HubSpotApiError as e:
                # Without that type's scope; the type itself is skipped and named in the sync's notice.
                if isinstance(e, (HubSpotAuthError, HubSpotQuotaError)) or e.response.status_code != HTTPStatus.FORBIDDEN:
                    raise
                continue
            for pipeline in data.get("results") or []:
                directory.pipelines[(object_type, str(pipeline["id"]))] = pipeline.get("label")
                for stage in pipeline.get("stages") or []:
                    metadata = stage.get("metadata") or {}
                    directory.stages[(object_type, str(stage["id"]))] = {
                        "label": stage.get("label"),
                        "state": metadata.get("ticketState"),
                    }
        return directory

    async def _withdraw_all_access(self) -> None:
        """The creator is no longer an active HubSpot user: nobody may read this connector's records.

        The next successful sync gives the creator access again.
        """
        users = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
        if users:
            await self.data_entities_processor.withdraw_app_user_access(self.connector_id, users)

    async def _find_me(self, directory: Directory) -> Me:
        """The HubSpot user whose email is the creator's, with their owner id and teams."""
        try:
            await self._load_creator_email(raise_on_error=True)
        except Exception as e:
            raise ConnectorInitError(f"The owner of {self.display_name} could not be looked up.") from e
        email = (self.creator_email or "").strip().lower()
        user = None
        async for page in self._pages("list users", "list_users", limit=PAGE_SIZE):
            user = next((u for u in page if (u.get("email") or "").strip().lower() == email), None)
            if user:
                break
        if not email or user is None:
            # The whole user list was read and the creator is not in it (removed from HubSpot).
            await self._withdraw_all_access()
            raise ConnectorInitError(
                f"No active HubSpot user has the email of the PipesHub account that set up {self.display_name}. "
                "Each person connects their own HubSpot user, signed in to PipesHub with the same email."
            )
        user_id = str(user["id"])
        owner_id = next((oid for oid, o in directory.owners.items() if o.get("user_id") == user_id), None)
        # The users API has no active flag; a deactivated user keeps no active owner.
        if owner_id is None:
            # Deactivated in HubSpot: records an earlier sync stored must stop being readable now.
            await self._withdraw_all_access()
            raise ConnectorInitError(
                f"The HubSpot user of the PipesHub account that set up {self.display_name} is deactivated or has no "
                "HubSpot owner record, so nothing was synced."
            )
        teams = (await self._api("list teams", "list_teams")).get("results") or []
        # Secondary teams count, as in HubSpot.
        team_ids = frozenset(str(t["id"]) for t in teams
                             if user_id in {str(u) for u in (t.get("user_ids") or []) + (t.get("secondary_user_ids") or [])})
        return Me(
            user_id=user_id,
            owner_id=owner_id,
            team_ids=team_ids,
            super_admin=bool(user.get("super_admin")),
        )

    async def _sync_record_groups(self, directory: Directory) -> None:
        base = f"https://{directory.ui_domain}"
        groups = [
            build_record_group(spec.name, spec.group_name, spec.group_type, self.connector_id,
                               f"{base}/contacts/{directory.portal_id}/objects/{spec.type_id}/views/all/list")
            for spec in OBJECT_SPECS
        ]
        groups.append(build_record_group(FILES_GROUP_ID, "Files", RecordGroupType.FILE_SHARE, self.connector_id,
                                         f"{base}/files/{directory.portal_id}/"))
        # An empty list clears the group grants a team-scope sync stored.
        await self.data_entities_processor.on_new_record_groups([(group, []) for group in groups])

    def _indexing_on(self, key: str) -> bool:
        return self.indexing_filters is None or self.indexing_filters.is_enabled(key, default=True)

    async def _sync_object_type(self, spec: ObjectSpec, directory: Directory, me: Me, *, reread: bool = False) -> None:
        saved = await self.records_sync_point.read_sync_point(spec.name)
        saved_since = (saved or {}).get("lastModifiedMs")
        since = None if reread else saved_since
        mine = access_filters(spec, me)
        # Taken before the listing, so a change made while it runs is read next time.
        started = get_epoch_timestamp_in_ms() - INDEX_LAG_MS
        newest = since or 0
        failed = FailedItems()
        if since is None and mine is not None and not reread:
            pages = self._search_pages(spec, 0, mine)
        elif since is None:
            pages = self._pages(f"list {spec.name}", "list_objects", spec.name, limit=PAGE_SIZE, properties=spec.all_properties)
        else:
            # Not narrowed to the user's records: one that stopped being theirs shows up here and is dropped.
            pages = self._search_pages(spec, int(since))
        written = 0
        async for objects in pages:
            await self._rebuild_client()
            stamps = [to_ms((o.get("properties") or {}).get(spec.modified_property)) or to_ms(o.get("updated_at")) for o in objects]
            try:
                written += await self._write_objects(spec, objects, directory, me)
            except (HubSpotAuthError, HubSpotQuotaError):
                raise
            except HubSpotApiError as e:
                # A linked-record read refused for a missing scope refuses the type, named in the sync's notice.
                if e.response.status_code == HTTPStatus.FORBIDDEN:
                    raise
                self._page_failed(spec, objects, failed, stamps)
            except Exception:
                self._page_failed(spec, objects, failed, stamps)
            newest = max([newest, *[s for s in stamps if s]])
        # Before the checkpoint moves: a failed sweep is retried with the same cutoff. A re-read lists only
        # active objects, so it sweeps from the saved checkpoint too.
        if saved_since is not None and spec.lists_archived:
            await self._delete_archived(spec, int(saved_since))
        checkpoint = started if since is None else min(newest, started)
        await self.records_sync_point.update_sync_point(spec.name, {"lastModifiedMs": failed.checkpoint(checkpoint)})
        self.logger.info("HubSpot connector %s: %d %s written, %d failed", self.connector_id, written, spec.name, failed.count)

    def _page_failed(self, spec: ObjectSpec, objects: list[dict[str, Any]], failed: FailedItems, stamps: list[int | None]) -> None:
        self.logger.exception(
            "HubSpot connector %s: writing %d %s (ids %s..%s) failed",
            self.connector_id, len(objects), spec.name, objects[0].get("id"), objects[-1].get("id"),
        )
        self._coverage_complete = False
        for stamp in stamps:
            failed.add(stamp)

    async def _search_pages(
        self, spec: ObjectSpec, since: int, access: list[dict[str, Any]] | None = None
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Objects modified at or after ``since`` (and matching one ``access`` filter), oldest first,
        restarting the query before HubSpot's result cap."""
        lower = since
        while True:
            after, seen, newest = None, 0, lower
            while True:
                data = await self._api(
                    f"search {spec.name} modified since {lower}",
                    "search_objects",
                    spec.name,
                    filter_groups=[
                        {"filters": [{"propertyName": spec.modified_property, "operator": "GTE", "value": str(lower)},
                                     *([condition] if condition else [])]}
                        for condition in (access or [None])
                    ],
                    sorts=[{"propertyName": spec.modified_property, "direction": "ASCENDING"}],
                    properties=spec.all_properties,
                    limit=PAGE_SIZE,
                    after=after,
                )
                results = list(data.get("results") or [])
                yield results
                seen += len(results)
                for obj in results:
                    newest = max(newest, to_ms((obj.get("properties") or {}).get(spec.modified_property)) or newest)
                after = _repeat_safe_next(data, after, f"search {spec.name}")
                if not after:
                    return
                # The page starting at 9,900 is still within HubSpot's 10,000-result cap.
                if seen + PAGE_SIZE > SEARCH_RESULT_CAP:
                    break
            if newest <= lower:
                raise RuntimeError(f"More than {SEARCH_RESULT_CAP} HubSpot {spec.name} share one modified time; cannot page past them")
            lower = newest

    async def _read_linked(
        self, spec: ObjectSpec, object_ids: list[str]
    ) -> tuple[dict[str, dict[str, list[str]]], dict[str, dict[str, Any]]]:
        """Each object's linked ids by type, and the linked contacts, companies, deals and tickets themselves."""
        linked_ids: dict[str, dict[str, list[str]]] = {oid: {} for oid in object_ids}
        wanted: dict[str, set[str]] = {}
        for to_type in spec.links_to:
            data = await self._api(f"read {spec.name} links to {to_type}", "batch_read_associations", spec.name, to_type, object_ids)
            for result in data.get("results") or []:
                from_id = str((result.get("_from") or {}).get("id"))
                ids = [str(link["to_object_id"]) for link in result.get("to") or []]
                linked_ids.setdefault(from_id, {})[to_type] = ids
                # All of them: whether each is the user's decides the link; only the first MAX_LINKED are named.
                wanted.setdefault(to_type, set()).update(ids)
        details: dict[str, dict[str, Any]] = {}
        for to_type, ids in wanted.items():
            id_list = sorted(ids)
            for start in range(0, len(id_list), PAGE_SIZE):
                data = await self._api(
                    f"read linked {to_type}", "batch_read_objects", to_type, id_list[start:start + PAGE_SIZE],
                    properties=list(LINKED_PROPERTIES[to_type]) + list(ACCESS_PROPERTIES),
                )
                for obj in data.get("results") or []:
                    details[f"{to_type}:{obj['id']}"] = obj
        return linked_ids, details

    async def _write_objects(self, spec: ObjectSpec, objects: list[dict[str, Any]], directory: Directory, me: Me) -> int:
        mine = [o for o in objects if is_mine(spec, o.get("properties") or {}, me)]
        mine_ids = {str(o["id"]) for o in mine}
        await self._forget([external_id(spec, str(o["id"])) for o in objects if str(o["id"]) not in mine_ids])
        if not mine:
            return 0
        # No grants: records inherit up to the App. replace_permissions clears what a team-scope sync stored.
        batch = [(record, []) for _, record, _ in await self._build_records(spec, mine, directory, me)]
        await self.data_entities_processor.on_new_records(batch, replace_permissions=True)
        return len(batch)

    async def _forget(self, external_ids: list[str]) -> None:
        """Delete the stored records among these: they are no longer the user's."""
        stored = [
            record_external_id for record_external_id in external_ids
            if await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, record_external_id, raise_on_error=True
            )
        ]
        await self._delete_each(stored)

    async def _build_records(
        self, spec: ObjectSpec, objects: list[dict[str, Any]], directory: Directory, me: Me
    ) -> list[tuple[dict[str, Any], Record, str]]:
        linked_ids, details = await self._read_linked(spec, [str(o["id"]) for o in objects])
        # Only linked records that are the user's own: no placeholder, and no name, for one they cannot see.
        def visible(to_type: str, object_id: str) -> bool:
            linked_spec = SPECS_BY_NAME.get(to_type)
            if linked_spec is None or sees_all(linked_spec, me):
                return True
            obj = details.get(f"{to_type}:{object_id}")
            return obj is not None and is_mine(linked_spec, obj.get("properties") or {}, me)
        details = {key: obj for key, obj in details.items() if visible(*key.split(":", 1))}
        linked_ids = {oid: {t: [i for i in ids if visible(t, i)] for t, ids in by_type.items()}
                      for oid, by_type in linked_ids.items()}
        index = self._indexing_on(spec.name)
        built = []
        for obj in objects:
            ids = linked_ids.get(str(obj["id"])) or {}
            linked = {t: [details[f"{t}:{i}"] for i in v if f"{t}:{i}" in details] for t, v in ids.items()}
            markdown = render_markdown(spec, obj, linked, directory)
            record = build_record(spec, obj, markdown, ids, directory, self.connector_id, index=index)
            built.append((obj, record, markdown))
        return built

    async def _delete_archived(self, spec: ObjectSpec, since: int) -> None:
        """Delete records HubSpot archived (deleted or merged away) since the last run."""
        cutoff = since - INDEX_LAG_MS
        deleted = 0
        async for page in self._pages(f"list archived {spec.name}", "list_objects", spec.name,
                                      limit=PAGE_SIZE, properties=["hs_object_id"], archived=True):
            for obj in page:
                archived_at = to_ms(obj.get("archived_at"))
                if archived_at is not None and archived_at >= cutoff:
                    await self.data_entities_processor.delete_record_by_external_id(
                        self.connector_id, f"{spec.type_id}:{obj['id']}"
                    )
                    deleted += 1
        if deleted:
            self.logger.info("HubSpot connector %s: deleted %d archived %s", self.connector_id, deleted, spec.name)

    async def _revoke_files(self) -> None:
        """Files have no owner and the API does not say who may open the file manager: Super Admins only.

        Every stored file goes, not what the file search returns: it hides archived and hidden files.
        """
        records = await self.data_entities_processor.get_records_by_record_type(self.connector_id, RecordType.FILE)
        await self._delete_each([record.external_record_id for record in records])

    async def _delete_each(self, external_ids: list[str]) -> None:
        """Delete these stored records, trying every one; one that fails must not keep the others readable."""
        failed = 0
        for record_external_id in external_ids:
            try:
                await self.data_entities_processor.delete_record_by_external_id(self.connector_id, record_external_id)
            except Exception:
                self.logger.exception("HubSpot connector %s: deleting a record failed", self.connector_id)
                failed += 1
        if failed:
            self._coverage_complete = False
            # Raised after the others were tried, so the caller's checkpoint stays behind and it is retried.
            raise RuntimeError(f"{failed} of {len(external_ids)} HubSpot records could not be deleted")

    async def _sync_files(self, directory: Directory, *, reread: bool = False) -> None:
        saved = await self.records_sync_point.read_sync_point(FILES_SYNC_KEY)
        since = None if reread else (saved or {}).get("lastModifiedMs")
        started = get_epoch_timestamp_in_ms() - INDEX_LAG_MS
        index = self._indexing_on("files")
        failed = FailedItems()
        lower, newest = since, since or 0
        while True:
            after, seen = None, 0
            updated_gte = datetime.fromtimestamp(lower / 1000, tz=timezone.utc) if lower else None
            while True:
                data = await self._api("search files", "search_files", limit=PAGE_SIZE, after=after,
                                       updated_at_gte=updated_gte, sort=["updatedAt"])
                files = [f for f in data.get("results") or [] if not f.get("archived")]
                stamps = [to_ms(f.get("updated_at")) for f in files]
                if files:
                    try:
                        await self.data_entities_processor.on_new_records(
                            [(build_file_record(f, directory, self.connector_id, index=index), []) for f in files],
                            replace_permissions=True,
                        )
                    except Exception:
                        self.logger.exception("HubSpot connector %s: writing %d files failed", self.connector_id, len(files))
                        self._coverage_complete = False
                        for stamp in stamps:
                            failed.add(stamp)
                newest = max([newest, *[s for s in stamps if s]])
                seen += len(data.get("results") or [])
                after = _repeat_safe_next(data, after, "search files")
                if not after or seen + PAGE_SIZE > SEARCH_RESULT_CAP:
                    break
            if not after:
                break
            if lower is not None and newest <= lower:
                raise RuntimeError(f"More than {SEARCH_RESULT_CAP} HubSpot files share one updated time; cannot page past them")
            lower = newest
        checkpoint = started if since is None else min(newest, started)
        await self.records_sync_point.update_sync_point(FILES_SYNC_KEY, {"lastModifiedMs": failed.checkpoint(checkpoint)})

    # ---- content ----

    async def stream_record(
        self, record: Record, user_id: str | None = None, convertTo: str | None = None
    ) -> StreamingResponse:
        try:
            await self._rebuild_client()
        except ValueError as e:
            raise connector_not_ready(self.display_name) from e
        kind, _, object_id = record.external_record_id.partition(":")
        try:
            if self._directory is None or self._me is None:
                self._directory = await self._read_directory()
                self._me = await self._find_me(self._directory)
            directory, me = self._directory, self._me
            if record.record_type == RecordType.FILE:
                if not me.super_admin:
                    raise map_source_status(HTTPStatus.FORBIDDEN, connector=self.display_name)
                signed = await self._api(f"get a download link for file {object_id}", "get_file_signed_url",
                                         object_id, expiration_seconds=300)
                return create_stream_record_response(
                    stream_content(signed["url"], record_id=record.id, file_name=record.record_name,
                                   connector=self.display_name),
                    filename=record.record_name,
                    mime_type=record.mime_type,
                )
            spec = SPECS_BY_TYPE_ID.get(kind)
            if spec is None:
                raise not_found_at_source(self.display_name)
            obj = await self._api(f"read {spec.name} {object_id}", "get_object", spec.name, object_id,
                                  properties=spec.all_properties)
            # Read live: a record handed to someone else since the last sync is not served until it is dropped.
            if not is_mine(spec, obj.get("properties") or {}, me):
                raise map_source_status(HTTPStatus.FORBIDDEN, connector=self.display_name)
            [(_, _, markdown)] = await self._build_records(spec, [obj], directory, me)
        except ConnectorInitError as e:
            self.logger.warning("HubSpot connector %s: no HubSpot user to stream for", self.connector_id)
            raise map_source_status(HTTPStatus.FORBIDDEN, connector=self.display_name) from e
        except HubSpotApiError as e:
            self.logger.warning("HubSpot connector %s: streaming %s failed: %s", self.connector_id, record.external_record_id, e)
            retry_after = str(int(e.response.retry_after)) if e.response.retry_after else None
            raise map_source_status(e.response.status_code, connector=self.display_name, retry_after=retry_after) from e
        container = BlocksContainer(
            block_groups=[BlockGroup(
                index=0,
                name=record.record_name,
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.CONTENT,
                source_group_id=record.external_record_id,
                format=DataFormat.MARKDOWN,
                weburl=record.weburl or "",
                requires_processing=True,
                data=markdown,
            )],
            blocks=[],
        )
        return StreamingResponse(iter([container.model_dump_json().encode("utf-8")]), media_type=MimeTypes.BLOCKS.value)

    async def get_signed_url(self, record: Record) -> str | None:
        # File links expire in minutes; stream_record asks for a fresh one on every read.
        return None

    # ---- setup, filters, lifecycle ----

    async def test_connection_and_access(self) -> bool:
        await self.init()
        try:
            await self._api("read account details", "get_account_details")
        except HubSpotAuthError as e:
            self.logger.error("HubSpot connection test for connector %s failed: %s", self.connector_id, e)
            raise ConnectorInitError(
                f"HubSpot did not accept the sign-in for {self.display_name}. If you use a service key, check that it "
                "was copied in full and has not been rotated or deleted. If you use OAuth, sign in again."
            ) from e
        except HubSpotApiError as e:
            self.logger.error("HubSpot connection test for connector %s failed: %s", self.connector_id, e)
            raise ConnectorInitError(f"HubSpot refused {self.display_name}: {e.response.error}") from e
        missing = []
        for scope, method, args, kwargs in SCOPE_PROBES:
            try:
                await self._api(f"check scope {scope}", method, *args, **kwargs)
            except HubSpotApiError as e:
                if e.response.status_code != HTTPStatus.FORBIDDEN:
                    raise ConnectorInitError(f"HubSpot refused {self.display_name}: {e.response.error}") from e
                missing.append(scope)
        if missing:
            self.logger.error("HubSpot connector %s lacks scopes: %s", self.connector_id, ", ".join(missing))
            raise ConnectorInitError(
                f"{self.display_name} is missing the HubSpot scopes {', '.join(missing)}. Add them to the service key, "
                "or sign in again so the app asks for them."
            )
        try:
            await self._find_me(await self._read_directory())
        except HubSpotApiError as e:
            raise ConnectorInitError(f"HubSpot refused {self.display_name}: {e.response.error}") from e
        return True

    async def get_filter_options(
        self, filter_key: str, page: int = 1, limit: int = 20, search: str | None = None, cursor: str | None = None
    ) -> FilterOptionsResponse:
        raise ValueError(f"HubSpot has no dynamic filter {filter_key!r}")

    async def reindex_records(self, record_results: list[Record]) -> None:
        """Check each record at HubSpot: upsert what changed, re-publish the rest, drop what is no longer the user's."""
        if not record_results:
            return
        await self._rebuild_client()
        if self._directory is None or self._me is None:
            self._directory = await self._read_directory()
            self._me = await self._find_me(self._directory)
        directory, me = self._directory, self._me
        changed: list[tuple[Record, list]] = []
        unchanged: list[Record] = []
        gone: list[str] = []
        for record in record_results:
            kind, _, object_id = record.external_record_id.partition(":")
            spec = SPECS_BY_TYPE_ID.get(kind)
            if record.record_type == RecordType.FILE or spec is None:
                # A file's content is read fresh on every stream; only who may read it can change here.
                if record.record_type == RecordType.FILE and not me.super_admin:
                    gone.append(record.external_record_id)
                else:
                    unchanged.append(record)
                continue
            try:
                obj = await self._api(f"read {spec.name} {object_id}", "get_object", spec.name, object_id,
                                      properties=spec.all_properties)
            except HubSpotApiError as e:
                if e.response.status_code != HTTPStatus.NOT_FOUND:
                    raise
                continue  # Deleted at HubSpot: the sync's archive sweep removes it.
            if not is_mine(spec, obj.get("properties") or {}, me):
                gone.append(record.external_record_id)
                continue
            [(_, fresh, _)] = await self._build_records(spec, [obj], directory, me)
            if (fresh.external_revision_id, fresh.record_name) != (record.external_revision_id, record.record_name):
                changed.append((fresh, []))
            else:
                unchanged.append(record)
        if changed:
            await self.data_entities_processor.on_new_records(changed, replace_permissions=True)
        if unchanged:
            await self.data_entities_processor.reindex_existing_records(unchanged)
        if gone:
            await self._forget(gone)

    def handle_webhook_notification(self, notification: dict[str, Any]) -> None:
        self.logger.debug("HubSpot connector %s ignores webhooks", self.connector_id)

    async def cleanup(self) -> None:
        self._data_source = None
        self._client = None
        await self._release_thread_lease()
