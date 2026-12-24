"""The SharePoint connector's safety modules: what a run could not read, the tenant-wide claim groups, the
removal of what a complete listing lacks, the memory of known containers, and SharePoint REST reads that
retry rather than pass a failure off as an empty answer."""

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest
from azure.core.exceptions import ClientAuthenticationError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.registry.filters import FilterOperator, SyncFilterKey
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    GRAPH_PERMISSION_SYNC_POINT_KEY,
    PERMISSION_MODEL_SYNC_POINT_KEY,
    PERMISSION_MODEL_VERSION,
    PERMISSION_RESCAN_SYNC_POINT_KEY,
)
from app.connectors.sources.microsoft.sharepoint_online.container_tracker import (
    ContainerTracker,
)
from app.connectors.sources.microsoft.sharepoint_online.drive_reconciler import (
    DriveReconciler,
    Unlisted,
)
from app.connectors.sources.microsoft.sharepoint_online.everyone_groups import (
    EVERYONE,
    EVERYONE_EXCEPT_EXTERNAL,
    everyone_group_for_claim,
    everyone_groups,
)
from app.connectors.sources.microsoft.sharepoint_online.graph_permission_check import (
    GRAPH_PERMISSION,
    PERMISSION_RESCAN_HOURS_ENV,
    graph_sites_fullcontrol_missing,
    permission_rescan_due,
    permission_rescan_hours,
    permission_rescan_interval_text,
    permissions_stale,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
    SyncHealth,
)
from app.models.entities import AppUser
from app.models.permission import PermissionType
from app.services.notification.types import NotificationOutcome, NotificationSeverity
from app.utils.error_class import classify_error, level_for
from tests.support.log_capture import assert_not_logged_mock


class _Refused(Exception):
    log_error_class = "forbidden"


def _graph_error(status: int) -> ODataError:
    error = ODataError()
    error.response_status_code = status
    return error


class TestSyncHealth:
    def test_a_run_that_skipped_nothing_is_complete(self) -> None:
        health = SyncHealth()

        health.raise_if_incomplete()

        assert health.complete

    def test_a_skipped_part_makes_the_run_fail_and_names_it(self) -> None:
        health = SyncHealth()
        health.skipped("libraries of site HR", "listing failed")

        with pytest.raises(SharePointSyncIncomplete, match="libraries of site HR: listing failed"):
            health.raise_if_incomplete()
        assert not health.complete

    def test_the_summary_names_the_first_parts_and_counts_the_rest(self) -> None:
        health = SyncHealth()
        for n in range(7):
            health.skipped(f"part {n}", "x")

        assert health.summary(limit=2) == "part 0: x; part 1: x; and 5 more"

    @pytest.mark.parametrize(("skipped", "error_class"), [
        ([("unreadable", True)], "unavailable"),                  # a failed read of the source, logged where it failed
        ([("3 not removed", False)], "internal"),                 # a reason as text is ours unless the source's
        ([(_graph_error(403), False)], "forbidden"),              # Graph's own refusal, status on response_status_code
        ([(_graph_error(429), False)], "rate_limited"),
        ([(_Refused("403"), False)], "forbidden"),                # a class the exception declares
        ([(_Refused("403"), False), (RuntimeError("bug"), False)], "internal"),  # ours outranks the source's
        ([(RuntimeError("bug"), False), (_graph_error(403), False)], "internal"),
    ])
    def test_the_run_fails_with_the_class_of_what_it_skipped(self, skipped: list, error_class: str) -> None:
        self._assert_run_class(skipped, error_class)

    def test_a_sanitized_reason_takes_the_class_of_the_error_behind_it(self) -> None:
        health = SyncHealth()
        health.skipped("SharePoint groups of site HR", "Forbidden (sanitized)", cause=_graph_error(403))

        assert health.error_class == "forbidden" and health.problems == ["SharePoint groups of site HR: Forbidden (sanitized)"]

    @pytest.mark.parametrize(("behind", "error_class"), [
        (RuntimeError("stored users unreadable"), "internal"),  # the store behind source_accounts: ours
        (_graph_error(403), "forbidden"),                       # SharePoint's own refusal keeps its class
    ])
    async def test_an_unreadable_permission_read_takes_the_class_of_what_failed(self, behind, error_class) -> None:
        connector = _permission_connector(NOT_GRANTED)
        connector._health = SyncHealth()

        async def pages(_url: str, follow_next: bool = False) -> AsyncIterator[dict]:
            raise behind
            yield {}

        connector._sharepoint_rest_pages = pages
        assert await connector._get_role_assignment_grants("https://contoso/_api/web/roleassignments", "site") is None
        connector._health.skipped("permissions of site HR", "unreadable", source=True)

        assert connector._health.error_class == error_class

    @pytest.mark.parametrize(("status", "error_class"), [(403, "forbidden"), (429, "rate_limited"), (500, "upstream_5xx")])
    async def test_a_sharepoint_rest_refusal_behind_an_unreadable_read_stays_the_sources(self, status, error_class) -> None:
        connector = _permission_connector(NOT_GRANTED)
        connector._health = SyncHealth()
        connector._get_sharepoint_access_token = AsyncMock(return_value="token")
        answer = httpx.Response(status, request=httpx.Request("GET", "https://contoso.sharepoint.com/_api/web"))
        http_client = SimpleNamespace(get=AsyncMock(return_value=answer))

        with pytest.raises(RuntimeError) as raised:
            await connector._sharepoint_rest_get(http_client, "https://contoso.sharepoint.com/_api/web", "contoso.sharepoint.com")
        connector._note_unreadable(raised.value)

        assert connector._health.error_class == error_class

    async def test_a_group_whose_members_were_refused_does_not_make_its_grants_our_failure(self) -> None:
        connector = _permission_connector(NOT_GRANTED)
        connector._health = SyncHealth()
        connector._health.skipped("members of SharePoint group Owners on site s", "Forbidden", cause=_graph_error(403))
        connector._site_groups_read, connector._unreadable_site_groups = {"s"}, {"s": {"3"}}

        with pytest.raises(RuntimeError) as raised:
            connector._site_group_permissions("s", 3, PermissionType.READ)
        connector._note_unreadable(raised.value)

        assert connector._health.error_class == "forbidden"

    @pytest.mark.parametrize("read", [
        lambda c: c._list_site_drives("site"),
        lambda c: c._list_site_pages("site"),
        lambda c: c._drive_root_id("drive"),
        lambda c: c._get_drive_sharepoint_ids("drive"),
    ])
    @pytest.mark.parametrize(("behind", "error_class"), [(TypeError("bug"), "internal"), (_graph_error(403), "forbidden")])
    async def test_a_listing_read_as_none_takes_the_class_of_what_failed(self, read, behind, error_class) -> None:
        connector = _permission_connector(NOT_GRANTED)
        connector._health, connector._drive_roots, connector.site_cache = SyncHealth(), {}, {}
        connector.client = MagicMock()
        connector.client.drives.by_drive_id.return_value.get = AsyncMock(side_effect=behind)
        connector._graph_read = AsyncMock(side_effect=behind)

        assert await read(connector) is None
        connector._health.skipped("part", "unreadable", source=True)

        assert connector._health.error_class == error_class

    async def test_an_unreadable_item_permission_read_takes_the_class_of_what_failed(self) -> None:
        connector = _permission_connector(NOT_GRANTED)
        connector._health = SyncHealth()
        connector.msgraph_client = SimpleNamespace(get_file_permission=AsyncMock(return_value=[]))
        connector._convert_to_permissions = AsyncMock(side_effect=RuntimeError("stored users unreadable"))

        assert await connector._get_item_permissions("site", "drive", "item") is None

        assert connector._health.error_class == "internal"

    def _assert_run_class(self, skipped: list, error_class: str) -> None:
        health = SyncHealth()
        for n, (error, source) in enumerate(skipped):
            health.skipped(f"part {n}", error, source=source)

        with pytest.raises(SharePointSyncIncomplete) as raised:
            health.raise_if_incomplete()

        assert classify_error(raised.value) == error_class
        # sync_run.end: an alert only for our own failure.
        assert (level_for(error_class) == logging.ERROR) == (error_class == "internal")


class TestEveryoneGroups:
    @pytest.mark.parametrize(("login_name", "group"), [
        ("c:0-.f|rolemanager|spo-grid-all-users/0f6e", EVERYONE_EXCEPT_EXTERNAL),
        ("c:0(.s|true", EVERYONE),
        ("i:0#.f|membership|ana@contoso.com", None),
        ("c:0t.c|tenant|0f6e", None),
    ])
    def test_a_claim_names_its_group(self, login_name: str, group: str | None) -> None:
        assert everyone_group_for_claim(login_name) == group

    def test_guests_are_in_everyone_only_and_disabled_accounts_in_neither(self) -> None:
        def user(email: str, *, guest: bool = False, active: bool = True) -> AppUser:
            return AppUser(app_name="SHAREPOINT ONLINE", connector_id="c1", source_user_id=email, email=email,
                           full_name=email, is_active=active, is_guest=guest)

        groups = {g.source_user_group_id: [m.email for m in members] for g, members in everyone_groups(
            "SHAREPOINT ONLINE", "c1",
            [user("ana@contoso.com"), user("gus@partner.example", guest=True), user("old@contoso.com", active=False)],
        )}

        assert groups == {
            EVERYONE: ["ana@contoso.com", "gus@partner.example"],
            EVERYONE_EXCEPT_EXTERNAL: ["ana@contoso.com"],
        }


def _record(record_id: str, external_id: str) -> SimpleNamespace:
    return SimpleNamespace(id=record_id, external_record_id=external_id)


class TestDriveReconciler:
    async def test_only_records_the_source_confirms_gone_are_removed(self) -> None:
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(return_value=[
                _record("r1", "kept"), _record("r2", "gone"), _record("r3", "unlisted-but-there"),
            ]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )
        confirmed_gone = {"gone"}

        async def is_gone(external_id: str) -> Unlisted:
            return Unlisted.GONE if external_id in confirmed_gone else Unlisted.KEPT

        removed = await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", {"kept"}, is_gone
        )

        assert removed == 1
        processor.on_record_deleted.assert_awaited_once_with(record_id="r2")

    async def test_an_unlisted_record_the_source_still_has_is_noted_kept(self) -> None:
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(return_value=[
                _record("r1", "kept"), _record("r2", "gone"), _record("r3", "unlisted-but-there"),
            ]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )

        async def is_gone(external_id: str) -> Unlisted:
            return Unlisted.GONE if external_id == "gone" else Unlisted.KEPT

        await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", {"kept"}, is_gone
        )

        processor.note_kept_records.assert_called_once_with("c1", ["r3"])
        processor.on_record_deleted.assert_awaited_once_with(record_id="r2")

    async def test_an_unlisted_record_the_sync_filters_exclude_is_neither_removed_nor_noted_kept(self) -> None:
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(return_value=[_record("r1", "excluded"), _record("r2", "there")]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )

        async def probe(external_id: str) -> Unlisted:
            return Unlisted.OUT_OF_SCOPE if external_id == "excluded" else Unlisted.KEPT

        removed = await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", set(), probe
        )

        assert removed == 0
        processor.on_record_deleted.assert_not_awaited()
        processor.note_kept_records.assert_called_once_with("c1", ["r2"])

    async def test_a_listed_record_is_neither_probed_nor_noted(self) -> None:
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(return_value=[_record("r1", "listed"), _record("r2", "gone")]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )
        is_gone = AsyncMock(return_value=Unlisted.GONE)

        await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", {"listed"}, is_gone
        )

        is_gone.assert_awaited_once_with("gone")
        processor.note_kept_records.assert_not_called()

    async def test_stored_records_are_read_a_page_at_a_time(self) -> None:
        first = [_record(f"r{n:03d}", f"e{n}") for n in range(500)]
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(side_effect=[first, [_record("r999", "late")]]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )

        async def is_gone(external_id: str) -> Unlisted:
            return Unlisted.GONE if external_id == "late" else Unlisted.KEPT

        await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", {f"e{n}" for n in range(500)}, is_gone
        )

        assert processor.get_records_in_record_group.await_args_list[1].kwargs["after_key"] == "r499"
        processor.on_record_deleted.assert_awaited_once_with(record_id="r999")


class TestContainerTracker:
    async def test_remembers_the_ids_it_is_given(self) -> None:
        stored: dict = {}

        async def read(key: str) -> dict:
            return stored.get(key, {})

        async def update(key: str, sync_point_data: dict) -> None:
            stored[key] = sync_point_data

        tracker = ContainerTracker(SimpleNamespace(read_sync_point=read, update_sync_point=update), "k")
        assert await tracker.known() == set()

        await tracker.remember({"b", "a"})

        assert await tracker.known() == {"a", "b"}
        assert stored["k"] == {"ids": ["a", "b"]}


class TestCoverage:
    def test_a_connector_that_skipped_part_of_the_source_reports_an_incomplete_full_sync(self) -> None:
        from app.connectors.sources.microsoft.sharepoint_online.connector import (
            SharePointConnector,
        )

        connector = SharePointConnector.__new__(SharePointConnector)
        connector._health = SyncHealth()
        assert connector.full_sync_coverage() == FullSyncCoverage(complete=True)

        connector._health.skipped("site HR", "boom")

        assert connector.full_sync_coverage() == FullSyncCoverage(complete=False)


def _rest_connector(tokens: list[str]) -> object:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

    connector = SharePointConnector.__new__(SharePointConnector)
    connector.rate_limiter = asyncio.Semaphore(1)
    connector._get_sharepoint_access_token = AsyncMock(side_effect=tokens)
    return connector


def _answers(*responses: httpx.Response) -> MagicMock:
    client = MagicMock()
    client.get = AsyncMock(side_effect=list(responses))
    return client


class TestSharePointRestReads:
    URL = "https://contoso.sharepoint.com/sites/hr/_api/web/sitegroups"

    async def test_a_401_is_tried_once_more_with_the_credentials_current_token(self) -> None:
        connector = _rest_connector(["old", "new"])
        client = _answers(httpx.Response(401), httpx.Response(200, json={"d": {}}))

        response = await connector._sharepoint_rest_get(client, self.URL, "contoso.sharepoint.com")

        assert response.status_code == 200
        assert client.get.await_args_list[1].kwargs["headers"]["Authorization"] == "Bearer new"

    async def test_a_second_401_fails_the_read(self) -> None:
        connector = _rest_connector(["old", "new"])
        client = _answers(httpx.Response(401), httpx.Response(401))

        with pytest.raises(RuntimeError, match="answered 401"):
            await connector._sharepoint_rest_get(client, self.URL, "contoso.sharepoint.com")

    async def test_throttling_waits_as_told_then_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(asyncio, "sleep", sleep)
        connector = _rest_connector(["t", "t"])
        client = _answers(httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json={"d": {}}))

        response = await connector._sharepoint_rest_get(client, self.URL, "contoso.sharepoint.com")

        assert response.status_code == 200
        assert slept == [7]

    async def test_a_dropped_connection_is_tried_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def sleep(_seconds: float) -> None:
            return None

        monkeypatch.setattr(asyncio, "sleep", sleep)
        connector = _rest_connector(["t", "t"])
        client = MagicMock()
        client.get = AsyncMock(side_effect=[httpx.ConnectError("reset"), httpx.Response(200, json={"d": {}})])

        response = await connector._sharepoint_rest_get(client, self.URL, "contoso.sharepoint.com")

        assert response.status_code == 200


class _GraphError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.response_status_code = status


def _graph_client(root: object, permissions: object) -> SimpleNamespace:
    def answer(result: object) -> AsyncMock:
        return AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)

    site = SimpleNamespace(get=answer(root), permissions=SimpleNamespace(get=answer(permissions)))
    return SimpleNamespace(sites=SimpleNamespace(by_site_id=lambda _site_id: site))


def _credential(claims: object) -> SimpleNamespace:
    """The app's credential: its Graph token carries ``claims`` (an exception: the token cannot be had)."""
    if isinstance(claims, Exception):
        return SimpleNamespace(get_token=AsyncMock(side_effect=claims))
    token = claims if isinstance(claims, str) else jwt.encode(claims, "k" * 32, algorithm="HS256")
    return SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token=token)))


GRANTED = {"roles": ["Sites.Read.All", "Sites.FullControl.All"]}
NOT_GRANTED = {"roles": ["Sites.Read.All", "Sites.Selected"]}


class TestGraphPermissionCheck:
    @pytest.mark.parametrize(("claims", "missing"), [
        (GRANTED, False),
        (NOT_GRANTED, True),
        # Full control granted on chosen sites only, the root among them: still not the permission over every site.
        ({"roles": ["Sites.Selected"]}, True),
        ({}, True),
        ({"roles": "Sites.FullControl.All"}, True),
        (RuntimeError("no token"), None),
        ("not-a-jwt", None),
    ])
    async def test_only_the_permission_over_every_site_counts(self, claims: object, missing: bool | None) -> None:
        assert await graph_sites_fullcontrol_missing(_credential(claims)) is missing

    async def test_a_root_site_whose_permissions_read_proves_nothing(self) -> None:
        """the old check read the root site's permissions; a Sites.Selected grant on the root passed it."""
        credential = _credential({"roles": ["Sites.Selected"]})
        assert await graph_sites_fullcontrol_missing(credential) is True
        credential.get_token.assert_awaited_once_with("https://graph.microsoft.com/.default")


def _permission_connector(claims: object) -> object:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

    connector = SharePointConnector.__new__(SharePointConnector)
    connector.client = _graph_client("site", [])
    connector.credential = _credential(claims)
    connector.rate_limiter = asyncio.Semaphore(1)
    connector.logger = MagicMock()
    connector.created_by = "admin"
    connector.notify = AsyncMock()
    connector.notify_and_wait = AsyncMock(return_value=NotificationOutcome.SENT)
    stored: dict = {}

    async def read(key: str) -> dict:
        return stored.get(key, {})

    async def update(key: str, sync_point_data: dict) -> None:
        stored[key] = sync_point_data

    connector.drive_delta_sync_point = SimpleNamespace(read_sync_point=read, update_sync_point=update)
    return connector


class TestMissingGraphPermission:
    async def test_the_connection_test_passes_without_the_graph_permission(self) -> None:
        """A read-only app (no Sites.FullControl.All) is a supported setup: the re-scan keeps access right."""
        connector = _permission_connector(NOT_GRANTED)
        connector.client.sites.get = AsyncMock()

        async def rest_pages(_url: str) -> AsyncIterator[dict]:
            yield {}

        connector._sharepoint_rest_pages = rest_pages
        connector.sharepoint_domain = "https://contoso.sharepoint.com"
        connector.config_service = MagicMock()
        connector.connector_id = "conn-sp-1"
        no_filters = SimpleNamespace(get=lambda key, default=None: default)

        with patch("app.connectors.sources.microsoft.sharepoint_online.connector.load_connector_filters",
                   AsyncMock(return_value=(no_filters, MagicMock()))):
            assert await connector.test_connection_and_access() is True

    @pytest.mark.parametrize(("status", "named"), [(403, True), (404, False)])
    async def test_a_refused_permission_read_names_the_sharepoint_permission(
        self, monkeypatch: pytest.MonkeyPatch, status: int, named: bool
    ) -> None:
        from app.sources.client.http.read_only import ReadOnlyGuard

        connector = _permission_connector(NOT_GRANTED)
        connector._read_only = ReadOnlyGuard("SharePoint", connector.logger)  # the REST reads go through it
        connector.client.sites.get = AsyncMock()
        connector.sharepoint_domain = "https://contoso.sharepoint.com"
        connector._get_sharepoint_access_token = AsyncMock(return_value="token")
        transport = httpx.MockTransport(lambda _request: httpx.Response(status))
        # The read-only guard builds the REST client's transport: SharePoint answers through it.
        connector._read_only.httpx_transport = lambda *_a, **_k: transport

        if named:
            with pytest.raises(ConnectorInitError, match=r"Sites\.FullControl\.All of the SharePoint API"):
                await connector.test_connection_and_access()
        else:
            assert await connector.test_connection_and_access() is False

    async def test_the_admin_is_told_once_while_it_stays_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        connector = _permission_connector(NOT_GRANTED)

        assert await connector._report_missing_graph_permission() is True
        assert await connector._report_missing_graph_permission() is True

        connector.notify_and_wait.assert_awaited_once()
        sent = connector.notify_and_wait.await_args.kwargs
        assert sent["severity"] is NotificationSeverity.INFO
        assert GRAPH_PERMISSION in sent["message"]
        assert "every hour" in sent["message"]
        # A supported setup, told to its admin: never an alert.
        connector.logger.error.assert_not_called()

    async def test_a_notice_that_did_not_go_out_is_sent_by_the_next_run(self) -> None:
        from app.connectors.sources.microsoft.sharepoint_online.connector import (
            GRAPH_PERMISSION_SYNC_POINT_KEY,
        )

        connector = _permission_connector(NOT_GRANTED)
        del connector.notify, connector.notify_and_wait  # the real notification path, down to the broker
        publish = AsyncMock(side_effect=[False, True, True])  # the broker refuses the first publication
        connector._notification_service = SimpleNamespace(publish_notification=publish)
        connector._notification_cache = {}
        connector.connector_name, connector.connector_id, connector.scope = "SharePoint Online", "c-1", "team"
        connector.last_synced_by, connector.data_entities_processor = None, SimpleNamespace(org_id="org-1")
        connector.created_by = "admin"

        await connector._report_missing_graph_permission()
        # Kept as not told, so the next run tells it, and a later grant still reads as a change.
        assert await connector.drive_delta_sync_point.read_sync_point(GRAPH_PERMISSION_SYNC_POINT_KEY) == {
            "missing": True, "told": False}
        await connector._report_missing_graph_permission()
        await connector._report_missing_graph_permission()

        assert publish.await_count == 2  # sent by the second run, then told once
        assert await connector.drive_delta_sync_point.read_sync_point(GRAPH_PERMISSION_SYNC_POINT_KEY) == {
            "missing": True, "told": True}

    async def test_a_store_failure_behind_an_untrusted_user_listing_is_ours(self) -> None:
        connector = _permission_connector(NOT_GRANTED)
        connector._health = SyncHealth()
        connector.connector_id = "c-1"
        connector.data_entities_processor = SimpleNamespace(get_app_user_links=AsyncMock(side_effect=RuntimeError("bug")))

        assert await connector._withdraw_unlisted_app_users([MagicMock()]) is False

        assert connector._health.error_class == "internal"

    async def test_an_unclear_answer_tells_nobody(self) -> None:
        connector = _permission_connector(RuntimeError("no token"))

        assert await connector._report_missing_graph_permission() is None

        connector.notify_and_wait.assert_not_awaited()


_MINUTE_MS = 60_000


class TestPermissionRescan:
    """Without Graph Sites.FullControl.All, delta does not report a change to who can open an item with its own
    permissions; every item's permissions are read again once the interval has passed."""

    @pytest.mark.parametrize(("graph_missing", "minutes_ago", "due"), [
        (False, None, False),
        (False, 100_000, False),
        (True, None, True),
        (True, 59, False),
        (True, 60, True),
        (None, None, True),
        (None, 61, True),
        (None, 30, False),
    ])
    def test_due_only_when_delta_cannot_be_trusted_and_the_hour_passed(
        self, graph_missing: bool | None, minutes_ago: int | None, due: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        now = 1_800_000_000_000
        last = None if minutes_ago is None else now - minutes_ago * _MINUTE_MS
        assert permission_rescan_due(graph_missing=graph_missing, last_rescan_at_ms=last, now_ms=now) is due

    @pytest.mark.parametrize(("value", "hours"), [
        ("6", 6.0), ("0", 0.0), ("0.5", 0.5), ("", 1.0), ("abc", 1.0), ("-1", 1.0), ("inf", 1.0), ("nan", 1.0),
    ])
    def test_the_interval_falls_back_to_an_hour(self, value: str, hours: float, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PERMISSION_RESCAN_HOURS_ENV, value)
        assert permission_rescan_hours() == hours

    @pytest.mark.parametrize(("value", "text"), [("", "hour"), ("6", "6 hours"), ("0.5", "30 minutes"), ("0", "sync")])
    def test_the_admin_reads_the_interval(self, value: str, text: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PERMISSION_RESCAN_HOURS_ENV, value)
        assert permission_rescan_interval_text() == text

    @staticmethod
    def _connector(rescanned_minutes_ago: int | None, stored_at: object = None) -> object:
        connector = _permission_connector(NOT_GRANTED)
        stored: dict = {PERMISSION_MODEL_SYNC_POINT_KEY: {"version": PERMISSION_MODEL_VERSION}}
        if rescanned_minutes_ago is not None:
            now = int(datetime.now(timezone.utc).timestamp() * 1000)
            stored[PERMISSION_RESCAN_SYNC_POINT_KEY] = {"at": now - rescanned_minutes_ago * _MINUTE_MS}
        if stored_at is not None:
            stored[PERMISSION_RESCAN_SYNC_POINT_KEY] = {"at": stored_at}

        async def read(key: str) -> dict:
            return stored.get(key, {})

        async def update(key: str, sync_point_data: dict) -> None:
            stored[key] = sync_point_data

        connector.drive_delta_sync_point = SimpleNamespace(read_sync_point=read, update_sync_point=update)
        connector.stored = stored
        return connector

    @pytest.mark.parametrize(("graph_missing", "minutes_ago", "due"), [
        (True, 90, True), (True, 10, False), (False, 90, False), (None, None, True),
    ])
    async def test_a_run_reads_everything_when_the_rescan_is_due(
        self, graph_missing: bool | None, minutes_ago: int | None, due: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        assert await self._connector(minutes_ago)._full_read_due(graph_missing=graph_missing) is due

    async def test_an_unreadable_rescan_time_reads_everything(self) -> None:
        assert await self._connector(None, stored_at="yesterday")._full_read_due(graph_missing=True) is True

    async def test_an_old_permission_model_reads_everything_even_with_the_permission(self) -> None:
        connector = self._connector(10)
        connector.stored[PERMISSION_MODEL_SYNC_POINT_KEY] = {"version": PERMISSION_MODEL_VERSION - 1}
        assert await connector._full_read_due(graph_missing=False) is True

    async def test_a_complete_full_read_starts_the_next_interval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        connector = self._connector(120)
        assert await connector._full_read_due(graph_missing=True) is True

        started = int(datetime.now(timezone.utc).timestamp() * 1000)
        await connector._record_permissions_confirmed(started, full_read=True)

        assert connector.stored[PERMISSION_MODEL_SYNC_POINT_KEY] == {"version": PERMISSION_MODEL_VERSION}
        assert connector.stored[PERMISSION_RESCAN_SYNC_POINT_KEY] == {"at": started, "keepOnFullSync": True}
        assert await connector._full_read_due(graph_missing=True) is False

    async def test_the_interval_counts_from_when_the_confirming_run_began(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """a run that took 50 minutes and began 70 minutes ago leaves the next one due now."""
        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        connector = self._connector(None)
        began = int(datetime.now(timezone.utc).timestamp() * 1000) - 70 * _MINUTE_MS

        await connector._record_permissions_confirmed(began, full_read=True)

        assert await connector._full_read_due(graph_missing=True) is True

    async def test_a_delta_run_confirms_only_the_model_it_read(self) -> None:
        connector = self._connector(None)
        connector.stored[PERMISSION_MODEL_SYNC_POINT_KEY] = {"version": PERMISSION_MODEL_VERSION - 1}

        await connector._record_permissions_confirmed(1, full_read=False)

        assert connector.stored[PERMISSION_MODEL_SYNC_POINT_KEY] == {"version": PERMISSION_MODEL_VERSION - 1}
        assert connector.stored[PERMISSION_RESCAN_SYNC_POINT_KEY]["at"] == 1

    async def test_a_permission_granted_since_the_last_run_reads_everything_once(self) -> None:
        """Delta may never report a sharing change made before the grant."""
        connector = self._connector(10)
        connector.stored[GRAPH_PERMISSION_SYNC_POINT_KEY] = {"missing": True}
        connector.credential = _credential(GRANTED)

        assert await connector._report_missing_graph_permission() is False

        assert await connector._full_read_due(graph_missing=False) is True
        await connector._record_permissions_confirmed(1, full_read=True)
        assert await connector._full_read_due(graph_missing=False) is False

    async def test_a_grant_after_a_notice_that_was_not_sent_still_reads_everything_once(self) -> None:
        """The missing-permission notice failed, so nothing told was saved; the permission is granted after that."""
        connector = self._connector(10)
        connector.credential = _credential(NOT_GRANTED)
        connector.logger = MagicMock()
        connector.created_by = "admin"
        connector.notify_and_wait = AsyncMock(return_value=NotificationOutcome.FAILED)
        assert await connector._report_missing_graph_permission() is True
        connector.notify_and_wait = AsyncMock(return_value=NotificationOutcome.SENT)
        assert await connector._report_missing_graph_permission() is True
        connector.notify_and_wait.assert_awaited_once()  # told again, as it was not sent before

        connector.credential = _credential(GRANTED)
        assert await connector._report_missing_graph_permission() is False

        assert await connector._full_read_due(graph_missing=False) is True

    async def test_a_grant_right_after_a_notice_that_was_not_sent_reads_everything_once(self) -> None:
        connector = self._connector(10)
        connector.credential = _credential(NOT_GRANTED)
        connector.logger = MagicMock()
        connector.created_by = "admin"
        connector.notify_and_wait = AsyncMock(return_value=NotificationOutcome.FAILED)
        assert await connector._report_missing_graph_permission() is True

        connector.credential = _credential(GRANTED)
        assert await connector._report_missing_graph_permission() is False

        assert await connector._full_read_due(graph_missing=False) is True

    @pytest.mark.parametrize("before", ["none", "granted-before"])
    async def test_a_run_stopped_during_the_notice_then_a_grant_still_reads_everything_once(self, before: str) -> None:
        """The run is cancelled (a stop, a run timeout) while the notice waits for the broker: the permission is already
        recorded as missing, so a grant before the next run still reads as a change."""
        connector = self._connector(10)
        connector.logger = MagicMock()
        connector.created_by = "admin"
        connector.credential = _credential(GRANTED)
        if before == "granted-before":
            assert await connector._report_missing_graph_permission() is False
        await connector._record_permissions_confirmed(1, full_read=True)
        connector.credential = _credential(NOT_GRANTED)
        connector.notify_and_wait = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await connector._report_missing_graph_permission()

        connector.credential = _credential(GRANTED)
        assert await connector._report_missing_graph_permission() is False

        assert await connector._full_read_due(graph_missing=False) is True

    async def test_a_missing_permission_that_cannot_be_recorded_reads_everything_next_run(self) -> None:
        """The marker cannot be saved (the store refuses that write): no notice goes out, and the next run reads every
        item, so a grant before it cannot leave a sharing change unread."""
        connector = self._connector(10)
        connector.logger = MagicMock()
        connector.created_by = "admin"
        connector.credential = _credential(NOT_GRANTED)
        await connector._record_permissions_confirmed(1, full_read=True)
        store = connector.drive_delta_sync_point
        real = store.update_sync_point

        async def refuse_the_marker(key: str, sync_point_data: dict) -> None:
            if key == GRAPH_PERMISSION_SYNC_POINT_KEY:
                raise RuntimeError("store down")
            await real(key, sync_point_data)

        store.update_sync_point = refuse_the_marker
        connector.notify_and_wait = AsyncMock(return_value=NotificationOutcome.FAILED)
        with pytest.raises(RuntimeError):
            await connector._report_missing_graph_permission()  # run_sync takes it as "not told"
        connector.notify_and_wait.assert_not_awaited()
        store.update_sync_point = real

        connector.credential = _credential(GRANTED)
        assert await connector._report_missing_graph_permission() is False

        assert await connector._full_read_due(graph_missing=False) is True

    async def test_a_permission_granted_all_along_reads_nothing_again(self) -> None:
        connector = self._connector(10)
        connector.credential = _credential(GRANTED)

        assert await connector._report_missing_graph_permission() is False

        assert await connector._full_read_due(graph_missing=False) is False

    @pytest.mark.parametrize(("minutes_ago", "reflected"), [(61, True), (10, False)])
    async def test_a_sharing_change_delta_does_not_report_shows_after_the_interval(
        self, minutes_ago: int, reflected: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Alice is removed from a uniquely shared file and Bob added. Without the Graph permission, delta from the
        library's token reports nothing; once the interval has passed, the run lists the library in full and the
        file is written with the access the source has now."""
        from app.connectors.core.registry.filters import FilterCollection
        from app.connectors.sources.microsoft.sharepoint_online.connector import (
            DRIVE_CHECKPOINT,
        )
        from app.models.permission import EntityType, Permission, PermissionType
        from tests.unit.connectors.sources.test_sharepoint_connector_workflow import (
            _make_connector,
            _make_mock_drive_item,
            _mock_drive_root,
        )

        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        connector, dep, *_ = _make_connector()
        connector.sharepoint_domain = "https://contoso.sharepoint.com"
        connector.msgraph_client = MagicMock()
        _mock_drive_root(connector)
        connector.indexing_filters = FilterCollection()
        graph = _graph_client("site", _GraphError(403))
        connector.client.sites = graph.sites
        connector.rate_limiter = asyncio.Semaphore(1)
        now = int(datetime.now(timezone.utc).timestamp() * 1000)
        token = "https://graph.microsoft.com/v1.0/sites/s/drives/drive-1/root/delta?token=abc"
        stored = {
            PERMISSION_MODEL_SYNC_POINT_KEY: {"version": PERMISSION_MODEL_VERSION},
            PERMISSION_RESCAN_SYNC_POINT_KEY: {"at": now - minutes_ago * _MINUTE_MS},
        }

        async def read(key: str) -> dict:
            return stored.get(key) or {"deltaLink": token}

        connector.drive_delta_sync_point = SimpleNamespace(read_sync_point=read, update_sync_point=AsyncMock())
        dep.get_all_active_users = AsyncMock(return_value=[])
        source_access = {"item-1": [Permission(email="bob@contoso.com", type=PermissionType.READ, entity_type=EntityType.USER)]}

        async def process(item: object, *_args: object, **_kwargs: object) -> MagicMock:
            update = MagicMock(is_deleted=False, permissions_known=True)
            update.record.indexing_status = None
            update.new_permissions = source_access[item.id]
            return update

        connector._process_drive_item = AsyncMock(side_effect=process)

        async def delta(url: str) -> dict:
            items = [] if url == token else [_make_mock_drive_item("item-1", "plan.docx")]
            return {"drive_items": items, "next_link": None, "delta_link": token}

        connector.msgraph_client.get_delta_response_sharepoint = AsyncMock(side_effect=delta)

        connector._rewrite_all_items = await connector._full_read_due(graph_missing=await graph_sites_fullcontrol_missing(
            _credential(NOT_GRANTED)
        ))
        written = [r async for r in connector._process_drive_delta("site-1", "drive-1") if r is not DRIVE_CHECKPOINT]

        emails = [p.email for _record, permissions, _update in written for p in permissions]
        assert emails == (["bob@contoso.com"] if reflected else [])


_SITE_A = "contoso.sharepoint.com," + "a" * 8 + "-aaaa-aaaa-aaaa-" + "a" * 12 + "," + "b" * 8 + "-bbbb-bbbb-bbbb-" + "b" * 12
_SITE_B = "contoso.sharepoint.com," + "c" * 8 + "-cccc-cccc-cccc-" + "c" * 12 + "," + "d" * 8 + "-dddd-dddd-dddd-" + "d" * 12


def _site(site_id: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=site_id, name=name, display_name=name, web_url=f"https://contoso.sharepoint.com/sites/{name}",
        created_date_time=None, last_modified_date_time=None,
    )


def _selected_sites_graph(granted: dict[str, object]) -> SimpleNamespace:
    """A Graph client whose app holds Sites.Selected: only the granted sites read; the root site, the full site
    list and every other site answer 403. A granted value that is an exception is the answer for that site."""
    empty = SimpleNamespace(value=[], odata_next_link=None)

    def by_site_id(site_id: str) -> SimpleNamespace:
        answer = granted.get(site_id, _GraphError(403))
        get = AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock(return_value=answer)
        return SimpleNamespace(get=get, sites=SimpleNamespace(get=AsyncMock(return_value=empty)),
                               permissions=SimpleNamespace(get=AsyncMock(side_effect=_GraphError(403))))

    return SimpleNamespace(sites=SimpleNamespace(by_site_id=by_site_id, get=AsyncMock(side_effect=_GraphError(403))))


def _site_filter(*site_ids: str) -> SimpleNamespace:
    chosen = SimpleNamespace(value=list(site_ids), is_empty=lambda: not site_ids,
                             get_operator=lambda: SimpleNamespace(value=FilterOperator.IN))
    return SimpleNamespace(get=lambda key, default=None: chosen if key == SyncFilterKey.SITE_IDS else default)


def _selected_sites_connector(granted: dict[str, object], *chosen: str) -> object:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

    connector = SharePointConnector.__new__(SharePointConnector)
    connector.client = _selected_sites_graph(granted)
    connector.rate_limiter = asyncio.Semaphore(1)
    connector.logger = MagicMock()
    connector.site_cache = {}
    connector.filters = {}
    connector.enable_subsite_discovery = True
    connector.sync_filters = _site_filter(*chosen)
    connector._health = SyncHealth()
    connector.sharepoint_domain = "https://contoso.sharepoint.com"
    connector.connector_id = "conn-sp-1"
    connector.config_service = MagicMock()
    connector._withdrawn_site_ids = set()
    connector._unread_site_ids = set()
    return connector


class TestFreshnessBound:
    """Stored access not confirmed within two re-scan intervals is withdrawn until read again."""

    @pytest.mark.parametrize(("env", "minutes_ago", "stale"), [
        ("", None, True), ("", 119, False), ("", 120, True), ("6", 700, False), ("6", 720, True), ("0", 0, True),
    ])
    def test_stale_past_two_intervals_or_never_confirmed(
        self, env: str, minutes_ago: int | None, stale: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(PERMISSION_RESCAN_HOURS_ENV, env)
        now = 1_800_000_000_000
        confirmed = None if minutes_ago is None else now - minutes_ago * _MINUTE_MS
        assert permissions_stale(confirmed_at_ms=confirmed, now_ms=now) is stale

    @pytest.mark.parametrize("ahead_ms", [1, _MINUTE_MS, 10 * 60 * _MINUTE_MS])
    def test_a_confirmation_in_the_future_is_stale_and_due(self, ahead_ms: int, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stamp written by a clock running fast, or read after the clock was set back, proves nothing."""
        monkeypatch.delenv(PERMISSION_RESCAN_HOURS_ENV, raising=False)
        now = 1_800_000_000_000
        assert permissions_stale(confirmed_at_ms=now + ahead_ms, now_ms=now) is True
        assert permission_rescan_due(graph_missing=True, last_rescan_at_ms=now + ahead_ms, now_ms=now) is True
        assert permissions_stale(confirmed_at_ms=now, now_ms=now) is False


class TestSitesSelected:
    """An app granted full control on chosen sites only (Sites.Selected): it reads those sites and nothing else."""

    async def test_the_chosen_sites_are_read_by_id_without_listing_every_site(self) -> None:
        site = _site(_SITE_A, "pilot")
        connector = _selected_sites_connector({_SITE_A: site}, _SITE_A)

        sites = await connector._get_all_sites()

        assert [s.id for s in sites] == [_SITE_A]
        assert connector._health.complete
        assert connector._discovered_site_ids == {_SITE_A}
        connector.client.sites.get.assert_not_awaited()

    @pytest.mark.parametrize("status", [403, 404])
    async def test_a_chosen_site_answering_403_or_404_is_withdrawn_at_once(self, status: int) -> None:
        """Its grant was withdrawn (Sites.Selected), or it is gone: a definite answer, not a failed read."""
        connector = _selected_sites_connector({_SITE_A: _site(_SITE_A, "pilot"), _SITE_B: _GraphError(status)},
                                              _SITE_A, _SITE_B)

        sites = await connector._get_all_sites()

        assert [s.id for s in sites] == [_SITE_A]
        assert connector._withdrawn_site_ids == {_SITE_B}
        assert connector._unread_site_ids == set()
        assert connector._discovery_complete is True
        assert _SITE_B not in connector._discovered_site_ids

    @pytest.mark.parametrize("failure", [_GraphError(400), _GraphError(401), _GraphError(429), _GraphError(500),
                                         _GraphError(503), TimeoutError()], ids=str)
    async def test_a_chosen_site_that_fails_otherwise_is_unread_and_the_run_incomplete(self, failure: Exception) -> None:
        connector = _selected_sites_connector({_SITE_A: _site(_SITE_A, "pilot"), _SITE_B: failure}, _SITE_A, _SITE_B)

        sites = await connector._get_all_sites()

        assert [s.id for s in sites] == [_SITE_A]
        assert connector._unread_site_ids == {_SITE_B}
        assert connector._withdrawn_site_ids == set()
        assert not connector._health.complete
        assert connector._discovery_complete is False

    async def test_a_chosen_site_read_that_failed_on_our_side_gives_the_run_our_class(self) -> None:
        """A failure of ours behind the read is not recorded as a SharePoint outage."""
        connector = _selected_sites_connector({_SITE_A: _site(_SITE_A, "pilot"), _SITE_B: RuntimeError("bug")},
                                              _SITE_A, _SITE_B)

        await connector._get_all_sites()

        assert connector._health.error_class == "internal"
        assert_not_logged_mock(connector.logger, "bug")

    async def test_the_connection_test_reads_the_chosen_site_and_its_permissions(self) -> None:
        site = _site(_SITE_A, "pilot")
        connector = _selected_sites_connector({_SITE_A: site}, _SITE_A)
        read: list[str] = []

        async def rest_pages(url: str) -> AsyncIterator[dict]:
            read.append(url)
            yield {}

        connector._sharepoint_rest_pages = rest_pages
        with patch("app.connectors.sources.microsoft.sharepoint_online.connector.load_connector_filters",
                   AsyncMock(return_value=(connector.sync_filters, MagicMock()))):
            assert await connector.test_connection_and_access() is True

        assert read == [f"{site.web_url}/_api/web/roleassignments?$top=1"]
        connector.client.sites.get.assert_not_awaited()

    @pytest.mark.parametrize(("chosen", "removed"), [((_SITE_A,), True), ((), False)])
    async def test_a_site_the_filter_excludes_is_removed_even_when_it_no_longer_reads(
        self, chosen: tuple[str, ...], removed: bool
    ) -> None:
        """The grant on a site taken out of the filter was withdrawn too, so it answers 403. Its records go: kept,
        they would hold the access the site had when last read."""
        connector = _selected_sites_connector({_SITE_A: _site(_SITE_A, "pilot")}, *chosen)
        if not chosen:
            connector.sync_filters = SimpleNamespace(get=lambda key, default=None: default)
        connector._discovered_site_ids = {_SITE_A}
        connector._discovery_complete = True
        connector._filtered_out_site_ids = set()
        connector._filtered_out_sites = []
        connector.data_entities_processor = MagicMock(full_sync_running=MagicMock(return_value=False))
        connector.drive_delta_sync_point = SimpleNamespace(
            read_sync_point=AsyncMock(return_value={"ids": [_SITE_A, _SITE_B]}), update_sync_point=AsyncMock()
        )

        with pytest.MonkeyPatch.context() as patched:
            from app.connectors.sources.microsoft.sharepoint_online import (
                connector as module,
            )

            known = AsyncMock(return_value={_SITE_A, _SITE_B})
            patched.setattr(module.ContainerTracker, "known", known)
            patched.setattr(module.ContainerTracker, "remember", AsyncMock())
            await connector._remove_deleted_sites()

        assert (_SITE_B in connector._filtered_out_site_ids) is removed


def _known_sites_connector(chosen: tuple[str, ...], granted: dict[str, object], complete: bool) -> object:
    connector = _selected_sites_connector(granted, *chosen)
    connector._discovered_site_ids = {site_id for site_id, answer in granted.items() if site_id in chosen
                                      and not isinstance(answer, Exception)}
    connector._discovery_complete = complete
    connector._filtered_out_site_ids = set()
    connector._filtered_out_sites = []
    connector.data_entities_processor = MagicMock(full_sync_running=MagicMock(return_value=False),
                                                  on_record_group_deleted=AsyncMock())
    connector.drive_delta_sync_point = SimpleNamespace(read_sync_point=AsyncMock(return_value={}),
                                                       update_sync_point=AsyncMock())
    return connector


_SITE_C = "contoso.sharepoint.com," + "e" * 8 + "-eeee-eeee-eeee-" + "e" * 12 + "," + "f" * 8 + "-ffff-ffff-ffff-" + "f" * 12


class TestSitesTheDiscoveryDidNotFind:
    """a site taken out of the filter goes whether or not it reads, even while another one is unread."""

    @pytest.mark.parametrize("complete", [True, False])
    async def test_an_excluded_unreadable_site_is_removed_whether_or_not_the_discovery_completed(
        self, complete: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.connectors.sources.microsoft.sharepoint_online import (
            connector as module,
        )

        # In [A, B]: B times out (unread), C was taken out of the filter and its grant withdrawn (403).
        connector = _known_sites_connector((_SITE_A, _SITE_B), {_SITE_A: _site(_SITE_A, "pilot")}, complete)
        connector._unread_site_ids = {_SITE_B}
        monkeypatch.setattr(module.ContainerTracker, "known", AsyncMock(return_value={_SITE_A, _SITE_B, _SITE_C}))
        monkeypatch.setattr(module.ContainerTracker, "remember", AsyncMock())

        await connector._remove_deleted_sites()

        assert _SITE_C in connector._filtered_out_site_ids
        assert _SITE_C not in {site.id for site in connector._filtered_out_sites}  # not readable: not held

    async def test_without_a_hold_an_excluded_site_is_not_even_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.connectors.sources.microsoft.sharepoint_online import (
            connector as module,
        )

        connector = _known_sites_connector((_SITE_A,), {_SITE_A: _site(_SITE_A, "pilot")}, True)
        probe = AsyncMock(return_value=(False, None))
        connector._graph_probe = probe
        monkeypatch.setattr(module.ContainerTracker, "known", AsyncMock(return_value={_SITE_A, _SITE_C}))
        monkeypatch.setattr(module.ContainerTracker, "remember", AsyncMock())

        await connector._remove_deleted_sites()

        assert connector._filtered_out_site_ids == {_SITE_C}
        probe.assert_not_awaited()

    async def test_an_included_site_an_incomplete_discovery_missed_is_unread(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.connectors.sources.microsoft.sharepoint_online import (
            connector as module,
        )

        connector = _known_sites_connector((), {}, False)
        connector.sync_filters = SimpleNamespace(get=lambda key, default=None: default)
        monkeypatch.setattr(module.ContainerTracker, "known", AsyncMock(return_value={_SITE_C}))
        monkeypatch.setattr(module.ContainerTracker, "remember", AsyncMock())

        await connector._remove_deleted_sites()

        assert connector._unread_site_ids == {_SITE_C}
        connector.data_entities_processor.on_record_group_deleted.assert_not_awaited()

    async def test_a_withdrawn_site_loses_its_records_and_delta_tokens(self) -> None:
        connector = _known_sites_connector((), {}, True)
        connector._forget_site = AsyncMock()

        await connector._withdraw_sites({_SITE_B})

        connector.data_entities_processor.on_record_group_deleted.assert_awaited_once_with(_SITE_B, "conn-sp-1")
        connector._forget_site.assert_awaited_once_with(_SITE_B)


class TestTokenFailure:
    async def test_a_credential_that_stops_working_is_reported_once_a_run(self) -> None:
        """Every SharePoint REST read asks for a token; the admin gets one notification, not one per read."""
        connector = _permission_connector(NOT_GRANTED)
        connector.sharepoint_domain = "https://contoso.sharepoint.com"
        connector.credential = SimpleNamespace(get_token=AsyncMock(side_effect=ClientAuthenticationError("expired")))
        connector._token_failure_notified = False

        assert await connector._get_sharepoint_access_token() is None
        assert await connector._get_sharepoint_access_token() is None

        connector.notify.assert_awaited_once()


class TestFilteredOutContainers:
    async def test_an_excluded_container_is_deleted_once_and_again_after_it_is_included_and_excluded_again(
        self,
    ) -> None:
        connector = _permission_connector(NOT_GRANTED)
        connector.connector_id = "c1"
        connector.data_entities_processor = SimpleNamespace(on_record_group_deleted=AsyncMock())
        forgotten: list[str] = []

        async def forget(group_id: str) -> None:
            forgotten.append(group_id)

        tracker = ContainerTracker(connector.drive_delta_sync_point, "k")
        await connector._remove_filtered_out(tracker, {"site-a", "site-b"}, forget)
        await connector._remove_filtered_out(tracker, {"site-a", "site-b"}, forget)
        await connector._remove_filtered_out(tracker, {"site-b"}, forget)
        await connector._remove_filtered_out(tracker, {"site-a", "site-b"}, forget)

        deleted = [c.args[0] for c in connector.data_entities_processor.on_record_group_deleted.await_args_list]
        assert deleted == ["site-a", "site-b", "site-a"]
        assert forgotten == deleted


class TestAnItemWhosePermissionsCannotBeRead:
    """Item level: inside the bound it keeps its stored access; past it, it loses it until read again."""

    @staticmethod
    def _connector(*, stale: bool, existing: object) -> tuple[object, object]:
        from app.config.constants.arangodb import Connectors
        from app.connectors.core.registry.filters import FilterCollection
        from tests.unit.connectors.sources.test_sharepoint_connector_workflow import (
            _make_connector,
        )

        connector, dep, _dsp, _cs, tx = _make_connector()
        connector.connector_name = Connectors.SHAREPOINT_ONLINE
        connector.msgraph_client = MagicMock(get_signed_url=AsyncMock(return_value=None))
        connector._drive_item_access = AsyncMock(return_value=None)
        connector._pass_drive_date_filters = MagicMock(return_value=True)
        connector._pass_extension_filter = MagicMock(return_value=True)
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector._permissions_stale = stale
        tx.get_record_by_external_id = AsyncMock(return_value=existing)
        dep.get_record_by_external_id = AsyncMock(return_value=existing)
        dep.get_file_record_by_id = AsyncMock(return_value=existing)
        dep.inheritance_when_unreadable = AsyncMock(return_value=True)
        return connector, dep

    @staticmethod
    def _stored(etag: str) -> MagicMock:
        from app.config.constants.arangodb import ProgressStatus

        existing = MagicMock(id="existing-id", external_revision_id=etag, quick_xor_hash="h", version=1,
                             record_status=ProgressStatus.NOT_STARTED.value, is_deleted=False)
        existing.delete_source = None
        return existing

    @pytest.mark.parametrize("etag", ["old-etag", "same-etag"], ids=["changed", "unchanged"])
    async def test_past_the_bound_its_grants_are_replaced_by_none(self, etag: str) -> None:
        from tests.unit.connectors.sources.test_sharepoint_connector_workflow import (
            _make_mock_drive_item,
        )

        connector, _dep = self._connector(stale=True, existing=self._stored(etag))
        item = _make_mock_drive_item("item-3", "plan.docx", e_tag="same-etag")

        result = await connector._process_drive_item(item, "site-1", "drive-1", [])

        assert result.record is not None
        assert result.record.inherit_permissions is False
        assert result.permissions_changed is True and result.new_permissions == []
        assert result.permissions_known is False  # the run stays incomplete, so the next one reads it again

    async def test_inside_the_bound_it_keeps_what_was_stored(self) -> None:
        from tests.unit.connectors.sources.test_sharepoint_connector_workflow import (
            _make_mock_drive_item,
        )

        connector, dep = self._connector(stale=False, existing=self._stored("old-etag"))
        item = _make_mock_drive_item("item-3", "plan.docx", e_tag="new-etag")

        result = await connector._process_drive_item(item, "site-1", "drive-1", [])

        assert result.permissions_changed is False
        assert result.record.inherit_permissions is True
        dep.inheritance_when_unreadable.assert_awaited_once()

    async def test_a_new_item_is_never_written_without_its_permissions(self) -> None:
        from tests.unit.connectors.sources.test_sharepoint_connector_workflow import (
            _make_mock_drive_item,
        )

        connector, _dep = self._connector(stale=True, existing=None)

        result = await connector._process_drive_item(_make_mock_drive_item("item-9", "new.docx"), "site-1", "drive-1", [])

        assert result.record is None
