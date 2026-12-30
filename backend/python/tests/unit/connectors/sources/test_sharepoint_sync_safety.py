"""The SharePoint connector's safety modules: what a run could not read, the tenant-wide claim groups, the
removal of what a complete listing lacks, the memory of known containers, and SharePoint REST reads that
retry rather than pass a failure off as an empty answer."""

import asyncio
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from azure.core.exceptions import ClientAuthenticationError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointRecordType,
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
    graph_sites_fullcontrol_missing,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
    SyncHealth,
)
from app.models.entities import AppUser
from app.models.permission import PermissionType
from app.services.notification.types import NotificationOutcome
from app.sources.client.http.read_only import ReadOnlyGuard
from app.utils.error_class import classify_error, level_for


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
        connector = _permission_connector([])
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
        connector = _permission_connector([])
        connector._health = SyncHealth()
        connector._get_sharepoint_access_token = AsyncMock(return_value="token")
        answer = httpx.Response(status, request=httpx.Request("GET", "https://contoso.sharepoint.com/_api/web"))
        http_client = SimpleNamespace(get=AsyncMock(return_value=answer))

        with pytest.raises(RuntimeError) as raised:
            await connector._sharepoint_rest_get(http_client, "https://contoso.sharepoint.com/_api/web", "contoso.sharepoint.com")
        connector._note_unreadable(raised.value)

        assert connector._health.error_class == error_class

    async def test_a_group_whose_members_were_refused_does_not_make_its_grants_our_failure(self) -> None:
        connector = _permission_connector([])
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
        connector = _permission_connector([])
        connector._health, connector._drive_roots, connector.site_cache = SyncHealth(), {}, {}
        connector.client = MagicMock()
        connector.client.drives.by_drive_id.return_value.get = AsyncMock(side_effect=behind)
        connector._graph_read = AsyncMock(side_effect=behind)

        assert await read(connector) is None
        connector._health.skipped("part", "unreadable", source=True)

        assert connector._health.error_class == error_class

    async def test_an_unreadable_item_permission_read_takes_the_class_of_what_failed(self) -> None:
        connector = _permission_connector([])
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

        unanswered = await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", {"kept"}, is_gone
        )

        assert unanswered == 0
        processor.on_record_deleted.assert_awaited_once_with(record_id="r2")

    async def test_one_the_source_does_not_answer_for_is_noted_kept_and_counted(self) -> None:
        processor = SimpleNamespace(
            get_records_in_record_group=AsyncMock(return_value=[_record("r1", "silent"), _record("r2", "gone"), _record("r3", "there")]),
            on_record_deleted=AsyncMock(),
            note_kept_records=MagicMock(),
        )
        answers = {"silent": Unlisted.UNREAD, "gone": Unlisted.GONE, "there": Unlisted.KEPT}

        async def probe(external_id: str) -> Unlisted:
            return answers[external_id]

        unanswered = await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", set(), probe
        )

        assert unanswered == 1
        processor.on_record_deleted.assert_awaited_once_with(record_id="r2")
        assert [c.args for c in processor.note_kept_records.call_args_list] == [("c1", ["r1"]), ("c1", ["r3"])]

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

        unanswered = await DriveReconciler(processor, "c1", SimpleNamespace(info=lambda *_: None)).remove_unlisted(
            "drive-1", set(), probe
        )

        assert unanswered == 0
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
    def test_a_connector_that_skipped_part_of_the_source_reports_it(self) -> None:
        from app.connectors.sources.microsoft.sharepoint_online.connector import (
            SharePointConnector,
        )

        connector = SharePointConnector.__new__(SharePointConnector)
        connector._health = SyncHealth()
        assert connector.full_sync_coverage() == FullSyncCoverage(complete=True, read_failed=False)

        connector._health.skipped("site HR", "boom", part="hr")
        assert connector.full_sync_coverage() == FullSyncCoverage(complete=True, read_failed=True), "kept, and the rest is removed"

        connector._health.skipped("the list of sites", "boom")
        assert connector.full_sync_coverage() == FullSyncCoverage(complete=False, read_failed=True)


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

    @pytest.mark.parametrize(("status", "expected"), [(403, "forbidden"), (404, "not_found"), (500, "upstream_5xx")])
    async def test_a_refusal_keeps_the_class_of_sharepoints_answer(self, status: int, expected: str) -> None:
        from app.utils import error_class

        connector = _rest_connector(["t"])

        with pytest.raises(RuntimeError) as refused:
            await connector._sharepoint_rest_get(_answers(httpx.Response(status)), self.URL, "contoso.sharepoint.com")

        assert error_class.classify_error(refused.value) == expected


class _GraphError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.response_status_code = status


def _graph_client(root: object, permissions: object) -> SimpleNamespace:
    def answer(result: object) -> AsyncMock:
        return AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)

    site = SimpleNamespace(get=answer(root), permissions=SimpleNamespace(get=answer(permissions)))
    return SimpleNamespace(sites=SimpleNamespace(by_site_id=lambda _site_id: site))


class TestGraphPermissionCheck:
    @pytest.mark.parametrize(("root", "permissions", "missing"), [
        ("site", [], False),
        ("site", _GraphError(403), True),
        ("site", _GraphError(429), None),
        ("site", _GraphError(503), None),
        (_GraphError(403), _GraphError(403), None),
    ])
    async def test_missing_only_when_the_site_reads_and_its_permissions_answer_403(
        self, root: object, permissions: object, missing: bool | None
    ) -> None:
        assert await graph_sites_fullcontrol_missing(_graph_client(root, permissions), asyncio.Semaphore(1)) is missing


def _permission_connector(permissions: object) -> object:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

    connector = SharePointConnector.__new__(SharePointConnector)
    connector.client = _graph_client("site", permissions)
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
    async def test_the_connection_test_names_the_missing_graph_permission(self) -> None:
        connector = _permission_connector(_GraphError(403))
        connector.client.sites.get = AsyncMock()

        async def rest_pages(_url: str) -> AsyncIterator[dict]:
            yield {}

        connector._sharepoint_rest_pages = rest_pages
        connector.sharepoint_domain = "https://contoso.sharepoint.com"

        with pytest.raises(ConnectorInitError, match=GRAPH_PERMISSION):
            await connector.test_connection_and_access()

    @pytest.mark.parametrize(("status", "named"), [(403, True), (404, False)])
    async def test_a_refused_permission_read_names_the_sharepoint_permission(
        self, monkeypatch: pytest.MonkeyPatch, status: int, named: bool
    ) -> None:
        connector = _permission_connector(_GraphError(403))
        connector._read_only = ReadOnlyGuard("SharePoint", connector.logger)  # the REST reads go through it
        connector.client.sites.get = AsyncMock()
        connector.sharepoint_domain = "https://contoso.sharepoint.com"
        connector._get_sharepoint_access_token = AsyncMock(return_value="token")
        transport = httpx.MockTransport(lambda _request: httpx.Response(status))
        # The guard builds the REST client's pool: SharePoint answers behind it, and the guard stays in front.
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *_a, **_k: transport)

        if named:
            with pytest.raises(ConnectorInitError, match=r"Sites\.FullControl\.All of the SharePoint API"):
                await connector.test_connection_and_access()
        else:
            assert await connector.test_connection_and_access() is False

    async def test_the_admin_is_told_once_while_it_stays_missing(self) -> None:
        connector = _permission_connector(_GraphError(403))

        await connector._report_missing_graph_permission()
        await connector._report_missing_graph_permission()

        connector.notify_and_wait.assert_awaited_once()
        assert "Sites.FullControl.All" in connector.notify_and_wait.await_args.kwargs["title"]
        # The tenant's setup, told to its admin: a WARNING, never an alert.
        connector.logger.warning.assert_called_once()
        connector.logger.error.assert_not_called()

    async def test_a_notice_that_did_not_go_out_is_sent_by_the_next_run(self) -> None:
        from app.connectors.sources.microsoft.sharepoint_online.connector import (
            GRAPH_PERMISSION_SYNC_POINT_KEY,
        )

        connector = _permission_connector(_GraphError(403))
        del connector.notify, connector.notify_and_wait  # the real notification path, down to the broker
        publish = AsyncMock(side_effect=[False, True, True])  # the broker refuses the first publication
        connector._notification_service = SimpleNamespace(publish_notification=publish)
        connector._notification_cache = {}
        connector.connector_name, connector.connector_id, connector.scope = "SharePoint Online", "c-1", "team"
        connector.last_synced_by, connector.data_entities_processor = None, SimpleNamespace(org_id="org-1")
        connector.created_by = "admin"

        await connector._report_missing_graph_permission()
        assert await connector.drive_delta_sync_point.read_sync_point(GRAPH_PERMISSION_SYNC_POINT_KEY) == {}
        await connector._report_missing_graph_permission()
        await connector._report_missing_graph_permission()

        assert publish.await_count == 2  # sent by the second run, then told once
        assert await connector.drive_delta_sync_point.read_sync_point(GRAPH_PERMISSION_SYNC_POINT_KEY) == {"missing": True}

    async def test_a_store_failure_behind_an_untrusted_user_listing_is_ours(self) -> None:
        connector = _permission_connector(_GraphError(403))
        connector._health = SyncHealth()
        connector.connector_id = "c-1"
        connector.data_entities_processor = SimpleNamespace(get_app_user_links=AsyncMock(side_effect=RuntimeError("bug")))

        assert await connector._withdraw_unlisted_app_users([MagicMock()]) is False

        assert connector._health.error_class == "internal"

    async def test_an_unclear_answer_tells_nobody(self) -> None:
        connector = _permission_connector(_GraphError(429))

        await connector._report_missing_graph_permission()

        connector.notify_and_wait.assert_not_awaited()


class TestTokenFailure:
    async def test_a_credential_that_stops_working_is_reported_once_a_run(self) -> None:
        """Every SharePoint REST read asks for a token; the admin gets one notification, not one per read."""
        connector = _permission_connector([])
        connector.sharepoint_domain = "https://contoso.sharepoint.com"
        connector.credential = SimpleNamespace(get_token=AsyncMock(side_effect=ClientAuthenticationError("expired")))
        connector._token_failure_notified = False

        assert await connector._get_sharepoint_access_token() is None
        assert await connector._get_sharepoint_access_token() is None

        connector.notify.assert_awaited_once()


def _group_store(*, stored: object, deleted: bool | Exception) -> SimpleNamespace:
    """A processor whose record group lookup answers ``stored`` and whose delete answers ``deleted`` (an exception is
    raised by either)."""
    return SimpleNamespace(
        get_record_group_by_external_id=AsyncMock(side_effect=[stored] if isinstance(stored, Exception) else None,
                                                  return_value=stored),
        on_record_group_deleted=AsyncMock(side_effect=[deleted] if isinstance(deleted, Exception) else None,
                                          return_value=deleted),
        full_sync_running=MagicMock(return_value=False),
    )


class TestRemovedContainers:
    """Each way the sync removes a site or library: the sync filters exclude it, or Graph answers 404 for it."""

    @staticmethod
    def _connector(processor: SimpleNamespace) -> object:
        connector = _permission_connector([])
        connector.connector_id = "c1"
        connector.data_entities_processor = processor
        connector._health = SyncHealth()
        connector._site_list_read, connector._discovered_site_ids = True, set()
        connector._removal_unfinished, connector.drive_delta_sync_point.delete_sync_point = set(), AsyncMock()
        connector._graph_probe = AsyncMock(return_value=(True, None))
        return connector

    async def _remove(self, connector: object, how: str) -> bool:
        """Run one removal of ``x``; whether the next run still has it to remove."""
        point = connector.drive_delta_sync_point
        if how == "filtered out":
            tracker = ContainerTracker(point, "k")
            await connector._remove_filtered_out(tracker, {"x"}, AsyncMock())
            return "x" not in await tracker.known()
        if how == "deleted library":
            tracker = ContainerTracker(point, "sharepoint-known-libraries/site")
            await tracker.remember({"x"})
            await connector._remove_deleted_libraries("site", set())
        else:
            tracker = ContainerTracker(point, "sharepoint-known-sites")
            await tracker.remember({"x"})
            assert await connector._remove_deleted_sites() == []
        return "x" in await tracker.known()

    @pytest.mark.parametrize("how", ["filtered out", "deleted library", "deleted site"])
    async def test_one_never_stored_is_not_deleted_and_not_tried_again(self, how: str) -> None:
        processor = _group_store(stored=None, deleted=False)

        assert await self._remove(self._connector(processor), how) is False

        processor.get_record_group_by_external_id.assert_awaited_once_with("c1", "x")
        processor.on_record_group_deleted.assert_not_awaited()

    @pytest.mark.parametrize("how", ["filtered out", "deleted library", "deleted site"])
    async def test_one_whose_delete_failed_is_deleted_by_the_next_run(self, how: str) -> None:
        processor = _group_store(stored=object(), deleted=False)
        connector = self._connector(processor)

        assert await self._remove(connector, how) is True

        processor.on_record_group_deleted.return_value = True
        assert await self._remove(connector, how) is False
        assert processor.on_record_group_deleted.await_count == 2

    @pytest.mark.parametrize("how", ["filtered out", "deleted library", "deleted site"])
    async def test_one_whose_delete_raised_is_deleted_by_the_next_run(self, how: str) -> None:
        """A write conflict or a busy database is let through by the delete: a failed removal, not the end of the sync."""
        processor = _group_store(stored=object(), deleted=RuntimeError("write conflict"))

        assert await self._remove(self._connector(processor), how) is True

        processor.on_record_group_deleted.assert_awaited_once_with("x", "c1")

    async def test_a_delete_that_raised_still_drops_the_delta_tokens_and_leaves_the_others_to_be_removed(self) -> None:
        processor = _group_store(stored=object(), deleted=True)
        processor.on_record_group_deleted.side_effect = [RuntimeError("write conflict"), True]
        connector = self._connector(processor)
        tracker, forget = ContainerTracker(connector.drive_delta_sync_point, "k"), AsyncMock()

        await connector._remove_filtered_out(tracker, {"x", "y"}, forget)

        assert [c.args for c in forget.await_args_list] == [("x",), ("y",)]
        assert await tracker.known() == {"y"}

    async def test_a_failed_lookup_is_not_taken_for_an_absent_one(self) -> None:
        processor = _group_store(stored=RuntimeError("database unavailable"), deleted=False)

        assert await self._remove(self._connector(processor), "filtered out") is True

        processor.on_record_group_deleted.assert_awaited_once_with("x", "c1")

    async def test_a_failed_delete_still_drops_the_delta_tokens(self) -> None:
        connector = self._connector(_group_store(stored=object(), deleted=False))
        forget = AsyncMock()

        await connector._remove_filtered_out(ContainerTracker(connector.drive_delta_sync_point, "k"), {"x"}, forget)

        forget.assert_awaited_once_with("x")


class TestFilteredOutContainers:
    async def test_an_excluded_container_is_deleted_once_and_again_after_it_is_included_and_excluded_again(
        self,
    ) -> None:
        connector = _permission_connector([])
        connector.connector_id = "c1"
        connector.data_entities_processor = _group_store(stored=object(), deleted=True)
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


GUIDS = "11111111-1111-1111-1111-111111111111,22222222-2222-2222-2222-222222222222"
ONEDRIVE_ID, SHARED_ID = f"contoso-my.sharepoint.com,{GUIDS}", f"contoso.sharepoint.com,{GUIDS}"


def _site(site_id: str, web_url: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=site_id, web_url=web_url, name="s", display_name="S", is_personal_site=None,
                           created_date_time=None, last_modified_date_time=None)


class TestOneDriveSitesNeverJoin:
    """Graph can list a site without its address, which is what told a person's OneDrive from a shared site."""

    @staticmethod
    def _connector(listed: list[SimpleNamespace], deleted: bool = True) -> object:
        connector = TestRemovedContainers._connector(_group_store(stored=object(), deleted=deleted))
        connector.filters = {"exclude_onedrive_sites": True}
        connector.enable_subsite_discovery = False
        connector.site_cache = {}
        connector.client = MagicMock()
        connector._filtered_out_site_ids, connector._filtered_out_sites = set(), []
        connector._pass_site_ids_filters = MagicMock(return_value=True)
        connector._graph_read = AsyncMock(side_effect=[None, SimpleNamespace(value=listed, odata_next_link=None)])
        return connector

    async def test_one_listed_without_its_address_is_left_out_and_a_shared_one_is_not(self) -> None:
        sites, complete = await self._connector([_site(ONEDRIVE_ID), _site(SHARED_ID)])._discover_sites()
        assert ([site.id for site in sites], complete) == ([SHARED_ID], True)

    async def test_one_whose_kind_cannot_be_told_is_not_synced_and_nothing_is_removed_for_it(self) -> None:
        sites, complete = await self._connector([_site("opaque-site-id"), _site(SHARED_ID)])._discover_sites()
        assert ([site.id for site in sites], complete) == ([SHARED_ID], False)

    @pytest.mark.parametrize("answer", [
        _site(ONEDRIVE_ID), _site(ONEDRIVE_ID, "https://contoso-my.sharepoint.com/personal/a"),
    ], ids=["no address", "address"])
    async def test_one_that_had_joined_is_removed(self, answer: SimpleNamespace) -> None:
        connector = self._connector([])
        connector._graph_probe = AsyncMock(return_value=(False, answer))
        tracker = ContainerTracker(connector.drive_delta_sync_point, "sharepoint-known-sites")
        await tracker.remember({ONEDRIVE_ID})

        assert await connector._remove_deleted_sites() == []

        connector.data_entities_processor.on_record_group_deleted.assert_awaited_once_with(ONEDRIVE_ID, "c1")
        assert await tracker.known() == set()

    @pytest.mark.parametrize("full_sync", [False, True], ids=["incremental", "full sync"])
    @pytest.mark.parametrize("deleted", [True, False], ids=["deleted", "delete failed"])
    async def test_a_removed_one_loses_its_delta_tokens_so_it_is_listed_in_full_if_it_comes_back(
        self, deleted: bool, full_sync: bool,
    ) -> None:
        """It still exists at the source: a kept token would report changes only, and its unchanged files stay missing.
        After a failed delete too, which may have removed some of them; the next run deletes it again."""
        connector = self._connector([], deleted=deleted)
        connector._graph_probe = AsyncMock(return_value=(False, _site(ONEDRIVE_ID)))
        connector.data_entities_processor.full_sync_running.return_value = full_sync
        connector._stored_record_groups = AsyncMock(return_value={ONEDRIVE_ID: None})
        point = connector.drive_delta_sync_point

        async def delete(key: str) -> None:
            await point.update_sync_point(key, sync_point_data={})

        point.delete_sync_point = delete
        tokens = {
            site_id: generate_record_sync_point_key(SharePointRecordType.DOCUMENT_LIBRARY.value, site_id, "drive")
            for site_id in (ONEDRIVE_ID, SHARED_ID)
        }
        for site_id, key in tokens.items():
            await ContainerTracker(point, f"sharepoint-known-libraries/{site_id}").remember({"drive"})
            await point.update_sync_point(key, sync_point_data={"deltaLink": "https://graph.microsoft.com/delta"})
        tracker = ContainerTracker(point, "sharepoint-known-sites")
        if not full_sync:  # a full sync forgets the remembered sites; the stored ones stand in for them
            await tracker.remember({ONEDRIVE_ID})

        assert await connector._remove_deleted_sites() == []

        assert await point.read_sync_point(tokens[ONEDRIVE_ID]) == {}
        assert await point.read_sync_point(tokens[SHARED_ID])
        assert await tracker.known() == (set() if deleted else {ONEDRIVE_ID})

        if not deleted:
            connector.data_entities_processor.on_record_group_deleted.return_value = True
            assert await connector._remove_deleted_sites() == []
            assert connector.data_entities_processor.on_record_group_deleted.await_count == 2
            assert await tracker.known() == set()

    async def test_nothing_is_deleted_when_its_delta_tokens_cannot_be_cleared(self) -> None:
        connector = self._connector([])
        connector._graph_probe = AsyncMock(return_value=(False, _site(ONEDRIVE_ID)))
        connector._forget_site = AsyncMock(side_effect=RuntimeError("store unavailable"))
        tracker = ContainerTracker(connector.drive_delta_sync_point, "sharepoint-known-sites")
        await tracker.remember({ONEDRIVE_ID})

        with pytest.raises(RuntimeError):
            await connector._remove_deleted_sites()

        connector.data_entities_processor.on_record_group_deleted.assert_not_awaited()
        assert await tracker.known() == {ONEDRIVE_ID}  # the next run removes it

    @pytest.mark.parametrize(("known", "answer", "synced"), [
        (SHARED_ID, None, False), ("opaque-site-id", _site("opaque-site-id"), False), (SHARED_ID, _site(SHARED_ID), True),
    ], ids=["not read", "kind unknown", "shared, no address"])
    async def test_a_site_not_known_to_be_a_onedrive_is_kept(self, known: str, answer: object, synced: bool) -> None:
        connector = self._connector([])
        connector._graph_probe = AsyncMock(return_value=(False, answer))
        tracker = ContainerTracker(connector.drive_delta_sync_point, "sharepoint-known-sites")
        await tracker.remember({known})

        assert [site.id for site in await connector._remove_deleted_sites()] == ([known] if synced else [])

        assert connector._unread_site_ids == (set() if synced else {known})
        connector.data_entities_processor.on_record_group_deleted.assert_not_awaited()
        assert await tracker.known() == {known}
