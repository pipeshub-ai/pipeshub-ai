"""SharePoint Online's folder filter picker (``folder_ids`` options), driven over a fake tenant.

The connector, the Graph SDK, the picker and the route are real; Graph answers from ``sharepoint_tenant_world``. A
full scroll is compared with what the sync reaches: the discovered sites (root, site list, subsites) or the chosen
ones, their libraries as ``/sites/{id}/drives`` lists them but Site Pages and those the library filter leaves out,
and every folder in them.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import types
import zlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from azure.core.exceptions import ClientAuthenticationError
from fastapi import HTTPException
from ms_graph_fakes import (
    FakeCheckpointStore,
    FakeRecordsDb,
    graph_error,
    json_response,
)
from sharepoint_behaviour_fakes import (
    CONNECTOR_ID,
    ready_connector,
    route_sharepoint_http,
)
from sharepoint_tenant_world import TENANT_URL, Tenant, site_id

from app.connectors.api import router as routes
from app.connectors.core.registry.filters import FilterSettingsUnavailableError
from app.connectors.sources.microsoft.sharepoint_online import folder_picker
from app.models.entities import RecordGroup, RecordGroupType

if TYPE_CHECKING:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

pytestmark = pytest.mark.asyncio

LOG = logging.getLogger("test.sharepoint.picker")


# ---- the world ----------------------------------------------------------------------------------------------------


def big_tenant(tenant: Tenant) -> Tenant:
    """Twelve sites (one with a subsite tree), OneDrive and embedded sites in the list, several libraries each
    (Site Pages and a hidden Site Assets among them), deep and wide folder trees, files, notebooks and shortcuts."""
    root = tenant.add_root()
    tenant.tree(tenant.add_drive(root, "Documents", url_name="Shared Documents"), 2, 2)
    for n in range(2, 14):
        site = tenant.add_site(n, f"site{n}")
        docs = tenant.add_drive(site, "Documents", url_name="Shared Documents")
        tenant.tree(docs, 3 if n % 3 else 1, 3 if n % 2 else 1)
        tenant.add_drive(site, "Site Pages", url_name="SitePages")
        assets = tenant.add_drive(site, "Site Assets", hidden=True)
        tenant.add_folder(assets, "Notebook assets")
        if n % 4 == 0:
            tenant.add_drive(site, "Empty")
        if n == 5:
            sub = tenant.add_site(100, "sub", parent=site.ident)
            tenant.tree(tenant.add_drive(sub, "Documents"), 2, 2, prefix="S")
            subsub = tenant.add_site(101, "subsub", parent=sub.ident)
            tenant.tree(tenant.add_drive(subsub, "Records"), 1, 4, prefix="R")
        if n == 6:
            tenant.add_folder(docs, "Team notebook", package=True)
            tenant.add_folder(docs, "Shortcut to elsewhere", remote=True)
    personal = tenant.add_site(200, "ana", web_url="https://contoso-my.sharepoint.com/personal/ana")
    tenant.add_folder(tenant.add_drive(personal, "Documents"), "Private")
    embedded = tenant.add_site(201, "loop", web_url=f"{TENANT_URL}/contentstorage/CSP_1")
    tenant.add_folder(tenant.add_drive(embedded, "Loop"), "Loop folder")
    return tenant


@pytest.fixture
def tenant(monkeypatch: pytest.MonkeyPatch) -> Tenant:
    world = Tenant()
    route_sharepoint_http(monkeypatch, world)
    return world


@pytest.fixture(autouse=True)
def instant_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The picker's retry and throttle waits are recorded instead of slept, and nothing paces the fake Graph."""
    slept: list[float] = []

    async def _sleep(delay: float, *_: object) -> None:
        slept.append(delay)

    monkeypatch.setattr(folder_picker, "asyncio", types.SimpleNamespace(**{**vars(folder_picker.asyncio), "sleep": _sleep}))
    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", AsyncMock())
    return slept


async def connector_for(tenant: Tenant, db: FakeRecordsDb | None = None) -> SharePointConnector:
    if not tenant.root:
        tenant.add_root()
    connector = await ready_connector(tenant, db or FakeRecordsDb(), FakeCheckpointStore())
    connector.rate_limiter = contextlib.nullcontext()
    tenant.requests.clear()
    return connector


def set_filters(connector: SharePointConnector, **values: dict[str, Any]) -> None:
    connector.config_service.config["filters"] = {"sync": {"values": values}}


def site_filter(operator: str, *sites: str) -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": list(sites)}


async def scroll(connector: SharePointConnector, search: str | None = None, limit: int = 20,
                 tenant: Tenant | None = None) -> tuple[list[tuple[str, str]], list[Any]]:
    """Every page until has_more is false, as the frontend follows them; each page must move the cursor."""
    options: list[tuple[str, str]] = []
    pages: list[Any] = []
    cursor = None
    while True:
        before = len(tenant.graph_requests()) if tenant else 0
        page = await connector.get_filter_options("folder_ids", limit=limit, search=search, cursor=cursor)
        page.calls = len(tenant.graph_requests()) - before if tenant else 0
        pages.append(page)
        options += [(o.id, o.label) for o in page.options]
        if not page.has_more:
            return options, pages
        assert page.cursor and page.cursor != cursor, "a page with more must move the cursor"
        cursor = page.cursor
        assert len(pages) < 2000, "the scroll never ended"


# ---- browsing ------------------------------------------------------------------------------------------------------


class TestFullScroll:
    async def test_every_folder_the_sync_reaches_appears_once_and_nothing_else(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)

        options, pages = await scroll(connector, tenant=tenant)

        ids = [value for value, _ in options]
        assert len(ids) == len(set(ids)), "no folder twice"
        assert dict(options) == tenant.reachable()
        assert len(ids) > 150
        assert all(len(p.options) <= 20 for p in pages)
        assert "Notebook assets" not in str(options) and "Private" not in str(options)
        assert "Loop folder" not in str(options) and "Shortcut to elsewhere" not in str(options)
        assert any("Team notebook" in label for _, label in options), "a notebook is a folder sync places"

    async def test_two_scrolls_give_the_same_folders_in_the_same_order(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)

        first, _ = await scroll(connector)
        connector._picker_cache = folder_picker.PickerCache()
        second, _ = await scroll(connector)

        assert first == second

    async def test_labels_name_the_path_the_library_and_the_site(self, tenant: Tenant) -> None:
        root = tenant.add_root()
        site = tenant.add_site(2, "Finance")
        a = tenant.add_drive(site, "Documents", url_name="Shared Documents")
        b = tenant.add_drive(tenant.add_site(3, "Legal"), "Documents", url_name="Shared Documents")
        q1 = tenant.add_folder(a, "2026")
        tenant.add_folder(a, "Q1", q1.ident)
        tenant.add_folder(b, "2026")
        del root
        connector = await connector_for(tenant)

        options, _ = await scroll(connector)

        assert sorted(label for _, label in options) == [
            "2026 (Documents · Finance)", "2026 (Documents · Legal)", "2026/Q1 (Documents · Finance)"]

    async def test_a_page_is_filled_to_its_limit_when_there_is_enough(self, tenant: Tenant) -> None:
        tenant.add_root()
        tenant.tree(tenant.add_drive(tenant.add_site(2, "s"), "Documents"), 7, 2)
        connector = await connector_for(tenant)

        _, pages = await scroll(connector)

        assert [len(p.options) for p in pages[:-1]] == [20] * (len(pages) - 1)

    async def test_a_deep_tree_keeps_a_small_cursor_and_loses_nothing(self, tenant: Tenant) -> None:
        tenant.add_root()
        drive = tenant.add_drive(tenant.add_site(2, "deep"), "Documents")
        tenant.tree(drive, 1, 40, prefix="level")
        tenant.tree(drive, 2, 3, prefix="wide")
        connector = await connector_for(tenant)

        options, pages = await scroll(connector, limit=3)

        assert dict(options) == tenant.reachable()
        assert max(len(p.cursor or "") for p in pages) <= folder_picker.CURSOR_TARGET_CHARS

    async def test_folders_of_a_children_listing_over_many_pages_are_all_offered(self, tenant: Tenant) -> None:
        tenant.add_root()
        drive = tenant.add_drive(tenant.add_site(2, "s"), "Documents")
        tenant.tree(drive, 23, 1)
        tenant.children_page_cap = 4
        connector = await connector_for(tenant)

        options, _ = await scroll(connector, limit=6)

        assert dict(options) == tenant.reachable()


    async def test_a_deep_tree_whose_folders_sit_past_the_first_children_page_ends_and_loses_nothing(
        self, tenant: Tenant,
    ) -> None:
        # Each level's chain folder sorts after eight siblings, on a later children page; levels past the cursor's
        # depth are found again from their parent, which must not restart that listing at its first page.
        tenant.add_root()
        drive = tenant.add_drive(tenant.add_site(2, "deep"), "Documents")
        parent = "root"
        for level in range(20):
            for i in range(8):
                tenant.add_folder(drive, f"a{level:02d}-{i}", parent)
            parent = tenant.add_folder(drive, f"z{level:02d}", parent).ident
        tenant.children_page_cap = 3
        connector = await connector_for(tenant)

        options, _ = await scroll(connector, limit=5)

        ids = [option_id for option_id, _ in options]
        assert len(ids) == len(set(ids)), "no folder is offered twice"
        assert dict(options) == tenant.reachable()


class TestBudget:
    async def test_no_page_spends_more_than_its_graph_calls(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)

        _, pages = await scroll(connector, tenant=tenant)

        assert max(p.calls for p in pages) <= folder_picker.PAGE_GRAPH_CALLS

    async def test_empty_pages_move_the_cursor_until_the_folders_further_on(self, tenant: Tenant) -> None:
        tenant.add_root()
        for n in range(2, 90):
            tenant.add_drive(tenant.add_site(n, f"empty{n}"), "Documents")
        last = tenant.add_site(90, "last")
        tenant.add_folder(tenant.add_drive(last, "Documents"), "Found")
        connector = await connector_for(tenant)

        options, pages = await scroll(connector, tenant=tenant)

        assert [label for _, label in options] == ["Found (Documents · last)"]
        assert len(pages) > 1 and all(not p.options for p in pages[:-1])

    async def test_a_page_out_of_time_answers_what_it_found_with_a_cursor(
        self, tenant: Tenant, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tenant.add_root()
        drive = tenant.add_drive(tenant.add_site(2, "s"), "Documents")
        tenant.tree(drive, 3, 3)
        connector = await connector_for(tenant)
        # Each Graph read takes two and a half seconds on the picker's own clock (the event loop's is left alone): the
        # page's twenty seconds run out part way.
        now = [0.0]
        monkeypatch.setattr(folder_picker, "_now", lambda: now[0])
        read = folder_picker._Reads._limited

        async def slow_read(self: Any, call: Any) -> Any:  # noqa: ANN401
            answer = await read(self, call)
            now[0] += 2.5
            return answer

        monkeypatch.setattr(folder_picker._Reads, "_limited", slow_read)

        page = await connector.get_filter_options("folder_ids", limit=20)

        assert 0 < len(page.options) < 20 and page.has_more and page.cursor

    async def test_a_throttle_on_the_last_call_answers_the_throttle_and_its_wait(
        self, instant_waits: list[float],
    ) -> None:
        reads = folder_picker._Reads(MagicMock(rate_limiter=contextlib.nullcontext()),
                                     folder_picker._Budget.start(60, 1))

        async def throttled(_config: object) -> int:
            raise _api_error(429, {"Retry-After": "2"})

        with pytest.raises(folder_picker.PickerThrottled) as raised:
            await reads(throttled)

        assert raised.value.retry_after_seconds == 2.0
        assert instant_waits == [], "no wait for a retry that has no call to make"


class TestCursor:
    @pytest.mark.parametrize("cursor", [
        "garbage", "s2.!!!", "s2." + "A" * 7000,
        "eyJmIjo0MCwiYiI6NDAsInEiOiJhYmMifQ",  # the old search cursor
        # Within the byte limits, but nested deeper than the JSON decoder goes.
        "s2." + base64.urlsafe_b64encode(zlib.compress(b'{"v":2,"x":' + b"[" * 50_000, 9)).decode().rstrip("="),
    ])
    async def test_a_cursor_that_does_not_decode_restarts_with_a_warning(
        self, tenant: Tenant, cursor: str, caplog: pytest.LogCaptureFixture,
    ) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        fresh = await connector.get_filter_options("folder_ids", limit=20)

        with caplog.at_level(logging.WARNING):
            page = await connector.get_filter_options("folder_ids", limit=20, cursor=cursor)

        assert [o.id for o in page.options] == [o.id for o in fresh.options]
        assert any(r.getMessage() == "sharepoint.folder_options.cursor_restarted" for r in caplog.records)

    async def test_a_cursor_for_another_page_size_or_search_restarts(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        first = await connector.get_filter_options("folder_ids", limit=20)
        fresh5 = await connector.get_filter_options("folder_ids", limit=5)

        other_limit = await connector.get_filter_options("folder_ids", limit=5, cursor=first.cursor)
        searched = await connector.get_filter_options("folder_ids", limit=20, search="F0", cursor=first.cursor)

        assert [o.id for o in other_limit.options] == [o.id for o in fresh5.options]
        assert searched.options and all("F0" in o.label for o in searched.options)

    async def test_a_cursor_from_before_a_filter_change_restarts(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        first = await connector.get_filter_options("folder_ids", limit=20)
        set_filters(connector, site_ids=site_filter("not_in", site_id(2)))
        fresh = await connector.get_filter_options("folder_ids", limit=20)

        page = await connector.get_filter_options("folder_ids", limit=20, cursor=first.cursor)

        assert [o.id for o in page.options] == [o.id for o in fresh.options]

    async def test_a_cursor_cannot_send_the_app_token_to_another_host(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        stack = [folder_picker._Frame("t", page="https://attacker.example/v1.0/sites?x=1")]
        key = folder_picker._query_key("b", [], 20, folder_picker._Scope.of(connector, _no_filters()))
        forged = folder_picker._encode({"v": 2, "m": "b", "k": key, "st": [f.to_json() for f in stack]})

        page = await connector.get_filter_options("folder_ids", limit=20, cursor=forged)

        assert page.options
        assert all(r.url.host in ("graph.microsoft.com", "login.microsoftonline.com") for r in tenant.requests)

    async def test_a_cursor_page_link_cannot_list_another_path(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        fresh = await connector.get_filter_options("folder_ids", limit=20)
        other = "/v1.0/drives/elsewhere/items/root/children"
        stack = [folder_picker._Frame("t", page=f"https://graph.microsoft.com{other}?$skiptoken=1")]
        key = folder_picker._query_key("b", [], 20, folder_picker._Scope.of(connector, _no_filters()))
        forged = folder_picker._encode({"v": 2, "m": "b", "k": key, "st": [f.to_json() for f in stack]})

        page = await connector.get_filter_options("folder_ids", limit=20, cursor=forged)

        assert [o.id for o in page.options] == [o.id for o in fresh.options], "the scroll starts again"
        assert not [r for r in tenant.requests if r.url.path == other]

    async def test_the_tenant_changing_between_pages_never_breaks_the_scroll(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        before = tenant.reachable()
        options: list[tuple[str, str]] = []
        removed: set[str] = set()
        cursor = None
        pages = 0
        while True:
            page = await connector.get_filter_options("folder_ids", limit=7, cursor=cursor)
            options += [(o.id, o.label) for o in page.options]
            pages += 1
            if pages == 3:
                # The folder the walk is in is deleted with what is under it, a folder is added in a library the
                # walk has passed, and the listings read so far are forgotten.
                drive_id, item_id = page.options[-1].id.split(":")
                removed = {k for k, v in before.items()
                           if k == page.options[-1].id or v.startswith(page.options[-1].label.split(" (")[0] + "/")}
                tenant.remove(drive_id, item_id)
                tenant.add_folder(tenant.drives[tenant.sites[tenant.root].drives[0]], "Late")
                connector._picker_cache = folder_picker.PickerCache()
            if not page.has_more:
                break
            cursor = page.cursor
            assert pages < 500

        ids = [value for value, _ in options]
        assert len(ids) == len(set(ids)), "no folder twice"
        assert set(before) - set(ids) <= removed, "only what was deleted under the walk is missed"
        assert set(ids) <= set(before) | set(tenant.reachable())


    async def test_a_cursor_into_a_site_or_library_out_of_scope_restarts_before_any_listing(
        self, tenant: Tenant,
    ) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        fresh = await connector.get_filter_options("folder_ids", limit=20)
        key = folder_picker._query_key("b", [], 20, folder_picker._Scope.of(connector, _no_filters()))
        personal = tenant.sites[site_id(200)].drives[0]
        assets = tenant.sites[site_id(2)].hidden_drives[0]
        forged = {
            "a OneDrive site": [folder_picker._Frame("t"), folder_picker._Frame("s", site_id(200)),
                                folder_picker._Frame("d", personal)],
            "a library the sync never lists": [folder_picker._Frame("t"), folder_picker._Frame("s", site_id(2)),
                                               folder_picker._Frame("d", assets)],
            "a library of another site": [folder_picker._Frame("t"), folder_picker._Frame("s", site_id(3)),
                                          folder_picker._Frame("d", tenant.sites[site_id(2)].drives[0])],
            "a subsite under a site it is not under": [
                folder_picker._Frame("t"), folder_picker._Frame("s", site_id(2)),
                folder_picker._Frame("s", site_id(200)), folder_picker._Frame("d", personal)],
        }
        for what, stack in forged.items():
            tenant.requests.clear()
            cursor = folder_picker._encode({"v": 2, "m": "b", "k": key, "st": [f.to_json() for f in stack]})

            page = await connector.get_filter_options("folder_ids", limit=20, cursor=cursor)

            assert [o.id for o in page.options] == [o.id for o in fresh.options], what
            assert not [r for r in tenant.requests if f"/drives/{stack[-1].ident}/" in r.url.path], what

    async def test_a_cursor_into_a_site_the_site_filter_now_leaves_out_restarts(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        set_filters(connector, site_ids=site_filter("in", site_id(4)))
        fresh = await connector.get_filter_options("folder_ids", limit=2)
        key = folder_picker._decode(fresh.cursor)["k"]
        drive = tenant.sites[site_id(2)].drives[0]
        stack = [folder_picker._Frame("t"), folder_picker._Frame("s", site_id(2)), folder_picker._Frame("d", drive)]
        cursor = folder_picker._encode({"v": 2, "m": "b", "k": key, "st": [f.to_json() for f in stack]})
        tenant.requests.clear()

        page = await connector.get_filter_options("folder_ids", limit=2, cursor=cursor)

        assert [o.id for o in page.options] == [o.id for o in fresh.options]
        assert not [r for r in tenant.requests if f"/drives/{drive}/" in r.url.path]


def _api_error(status: int, headers: dict[str, str] | None = None) -> Exception:
    from kiota_abstractions.api_error import APIError

    error = APIError()
    error.response_status_code = status
    error.response_headers = headers or {}
    return error


def _no_filters() -> Any:  # noqa: ANN401
    from app.connectors.core.registry.filters import FilterCollection

    return FilterCollection()


class TestScope:
    async def test_a_site_filter_of_not_in_leaves_its_folders_out(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        set_filters(connector, site_ids=site_filter("not_in", site_id(3), site_id(100)))

        options, _ = await scroll(connector)

        kept = [s for s in tenant.discovered() if s not in (site_id(3), site_id(100))]
        assert dict(options) == tenant.reachable(sites=kept)

    async def test_a_site_filter_of_in_lists_only_the_chosen_sites(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        chosen = [site_id(4), site_id(101), site_id(200), "contoso.sharepoint.com,deadbeef,gone"]
        set_filters(connector, site_ids=site_filter("in", *chosen))

        options, _ = await scroll(connector, tenant=tenant)

        assert dict(options) == tenant.reachable(sites=[site_id(4), site_id(101)])
        assert not any("/v1.0/sites?" in str(r.url) or str(r.url).endswith("/v1.0/sites") for r in tenant.requests), \
            "chosen sites need no site discovery"

    async def test_the_sites_chosen_in_the_form_are_listed_before_they_are_saved(self, tenant: Tenant) -> None:
        # Choosing a site and going on to its folders walked every site until the choice was saved.
        big_tenant(tenant)
        connector = await connector_for(tenant)
        connector._request_filter_context_group_paths = [site_id(4)]

        options, pages = await scroll(connector, tenant=tenant)

        assert dict(options) == tenant.reachable(sites=[site_id(4)])
        assert not any("/v1.0/sites?" in str(r.url) for r in tenant.requests), "and no other site is looked for"
        assert pages[0].calls < 6

    async def test_the_forms_sites_replace_the_saved_ones_and_keep_the_other_filters(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        excluded = tenant.sites[site_id(2)].drives[0]
        library = connector._normalize_document_library_url(tenant.drives[excluded].web_url)
        set_filters(connector, site_ids=site_filter("in", site_id(3)), drive_ids=site_filter("not_in", library))
        connector._request_filter_context_exclude_group_paths = [site_id(4)]

        options, _ = await scroll(connector)

        assert dict(options) == tenant.reachable(
            sites=[s for s in tenant.discovered() if s != site_id(4)], skip_libraries={excluded})

    async def test_a_library_filter_leaves_its_folders_out(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        excluded = tenant.sites[site_id(2)].drives[0]
        key = connector._normalize_document_library_url(tenant.drives[excluded].web_url)
        set_filters(connector, drive_ids=site_filter("not_in", key))

        options, _ = await scroll(connector)

        assert dict(options) == tenant.reachable(skip_libraries={excluded})

    async def test_saved_filters_that_cannot_be_read_raise_not_an_empty_list(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        connector.config_service.get_config = AsyncMock(side_effect=ConnectionError("store down"))

        with pytest.raises(FilterSettingsUnavailableError):
            await connector.get_filter_options("folder_ids", limit=20)


class TestRefusals:
    async def test_a_site_graph_refuses_or_lost_is_skipped_and_the_rest_listed(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        tenant.fail[f"/v1.0/sites/{site_id(3)}"] = graph_error(403, "accessDenied")
        tenant.fail[f"/v1.0/sites/{site_id(4)}"] = graph_error(404, "itemNotFound")

        options, _ = await scroll(connector)

        kept = [s for s in tenant.discovered() if s not in (site_id(3), site_id(4))]
        assert dict(options) == tenant.reachable(sites=kept)

    async def test_a_site_whose_subsites_cannot_be_expanded_is_read_without_them(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        path = f"/v1.0/sites/{site_id(2)}"

        def refuse_expanded_subsites(request: httpx.Request) -> httpx.Response:
            if "sites(" in tenant.query(request).get("$expand", ""):
                return graph_error(400, "BadRequest")
            return tenant._answer(request, path)

        tenant.fail[path] = refuse_expanded_subsites

        options, _ = await scroll(connector)

        assert dict(options) == tenant.reachable()

    async def test_a_library_or_folder_graph_refuses_is_skipped(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        refused_library = tenant.sites[site_id(2)].drives[0]
        tenant.fail[f"re:/v1\\.0/drives/{refused_library}/items/root/children"] = graph_error(403, "accessDenied")
        folder = next(i for i in tenant.folders_of(tenant.sites[site_id(3)].drives[0]) if i.parent == "root")
        tenant.fail[f"/v1.0/drives/{folder.drive}/items/{folder.ident}/children"] = graph_error(404, "itemNotFound")

        options, _ = await scroll(connector)

        expected = tenant.reachable(skip_libraries={refused_library})
        under = {k for k, v in expected.items() if v.startswith(f"{folder.name}/") and k.startswith(folder.drive)}
        assert dict(options) == {k: v for k, v in expected.items() if k not in under}

    async def test_a_refused_root_site_alone_still_lists_the_site_list(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        tenant.fail["/v1.0/sites/root"] = graph_error(403, "accessDenied")

        options, _ = await scroll(connector)

        assert dict(options) == tenant.reachable(), "Graph's site list repeats the root site"

    async def test_a_listing_that_gives_its_own_page_as_the_next_answers_an_error_not_a_loop(
        self, tenant: Tenant,
    ) -> None:
        tenant.add_root()
        drive = tenant.add_drive(tenant.add_site(2, "s"), "Documents")
        tenant.add_folder(drive, "A")
        connector = await connector_for(tenant)

        def same_page_again(request: httpx.Request) -> httpx.Response:
            return json_response({"value": [], "@odata.nextLink": str(request.url)})

        tenant.fail[f"re:/v1\\.0/drives/{drive.ident}/items/root/children"] = same_page_again

        status, detail, _ = await asyncio.wait_for(route(connector), 10)

        assert status == 502 and "Could not reach" in detail

    async def test_a_library_list_that_repeats_its_next_link_raises(self) -> None:
        reads = folder_picker._Reads(MagicMock(rate_limiter=contextlib.nullcontext()),
                                     folder_picker._Budget.start(60, 100))
        link = "https://graph.microsoft.com/v1.0/sites/x/drives?$skiptoken=1"
        builder = MagicMock()
        builder.with_url.return_value.get = AsyncMock(return_value=types.SimpleNamespace(
            value=[object()], odata_next_link=link))

        with pytest.raises(folder_picker.PickerPagingError):
            await folder_picker._all_pages(reads, builder, link)

        assert reads.calls == 1

    async def test_a_transient_failure_is_tried_again(self, tenant: Tenant, instant_waits: list[float]) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        answers = [graph_error(502, "badGateway"), httpx.ConnectError("reset")]

        def flaky(request: httpx.Request) -> httpx.Response:
            if answers:
                answer = answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return json_response({"value": [], "@odata.nextLink": None})

        tenant.fail["/v1.0/sites"] = flaky

        options, _ = await scroll(connector)

        assert options and instant_waits, "retried after a short wait"


# ---- the route's answers ---------------------------------------------------------------------------------------------


def options_request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1", "role": "admin"}
    request.headers = {}
    request.app.container.logger.return_value = LOG
    request.app.container.connectors_map = {}
    registry = AsyncMock()
    registry.get_connector_instance = AsyncMock(return_value={
        "_key": CONNECTOR_ID, "type": "SharePoint Online", "scope": "team", "createdBy": "u1",
        "authType": "OAUTH_ADMIN_CONSENT", "isActive": False, "isConfigured": True, "name": "SharePoint",
    })
    registry.get_connector_metadata = AsyncMock(return_value={"config": {"filters": {"sync": {"schema": {"fields": [
        {"name": "folder_ids", "optionSourceType": "dynamic"},
    ]}}}}})
    request.app.state.connector_registry = registry
    return request


async def route(connector: SharePointConnector, *, cursor: str | None = None, ids: list[str] | None = None,
                search: str | None = None, sites: list[str] | None = None, without: list[str] | None = None,
                limit: int = 20) -> tuple[int, Any, dict[str, str]]:
    with patch.object(routes, "check_beta_connector_access", AsyncMock()), \
         patch.object(routes, "_get_connector_from_container", return_value=connector):
        try:
            body = await routes.get_filter_field_options(
                CONNECTOR_ID, "folder_ids", options_request(), page=1, limit=limit, search=search, cursor=cursor,
                context_group_path=sites, exclude_context_group_path=without, ids=ids, graph_provider=AsyncMock(),
            )
            return 200, body, {}
        except HTTPException as exc:
            return exc.status_code, exc.detail, dict(exc.headers or {})


class TestRouteAnswers:
    async def test_two_requests_at_once_each_list_the_sites_they_were_sent(self, tenant: Tenant) -> None:
        """Both use the one connector: the second, sent while the first still reads, was answered with the first's sites."""
        big_tenant(tenant)
        connector = await connector_for(tenant)
        first_reads, go_on = asyncio.Event(), asyncio.Event()
        load = connector.config_service.get_config

        async def slow_once(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if not first_reads.is_set():
                first_reads.set()
                await go_on.wait()
            return await load(*args, **kwargs)

        with patch.object(connector.config_service, "get_config", slow_once):
            first = asyncio.create_task(route(connector, sites=[site_id(4)], limit=100))
            await first_reads.wait()
            others = [await route(connector, without=[site_id(4)], limit=100), await route(connector, sites=[site_id(1)], limit=100)]
            go_on.set()
            answers = [await first, *others]

        found = [{o["id"] for o in body["options"]} for _, body, _ in answers]
        of_4 = set(tenant.reachable(sites=[site_id(4)]))
        assert found[0] == of_4
        assert found[1] and not found[1] & of_4, "without that site is not only that site"
        assert found[2] == set(tenant.reachable(sites=[site_id(1)]))

    async def test_persistent_throttling_answers_429_with_retry_after(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        tenant.fail["re:/v1\\.0/.*"] = graph_error(429, "tooManyRequests", headers={"Retry-After": "37"})

        status, detail, headers = await route(connector)

        assert (status, headers.get("Retry-After")) == (429, "37")
        assert "Too many requests" in detail

    async def test_time_spent_behind_another_calls_throttle_answers_429_not_a_timeout(
        self, tenant: Tenant, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        monkeypatch.setattr(folder_picker, "PAGE_SECONDS", 0.2)
        connector.resilience._resume_at = asyncio.get_running_loop().time() + 45

        async def held(self: Any, call: Any) -> Any:  # noqa: ANN401
            await asyncio.Event().wait()

        monkeypatch.setattr(folder_picker._Reads, "_limited", held)

        status, detail, headers = await route(connector)

        assert status == 429 and 40 <= int(headers["Retry-After"]) <= 45
        assert "Too many requests" in detail

    async def test_a_short_throttle_is_waited_out_inside_the_request(
        self, tenant: Tenant, instant_waits: list[float],
    ) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        answers = [graph_error(429, "tooManyRequests", headers={"Retry-After": "2"})]

        def once(request: httpx.Request) -> httpx.Response:
            if answers:
                return answers.pop(0)
            tenant.fail.pop("/v1.0/sites/root")
            return tenant(request)

        tenant.fail["/v1.0/sites/root"] = once

        status, body, _ = await route(connector)

        assert status == 200 and body["options"]
        assert 2.0 in instant_waits

    async def test_throttling_after_some_folders_answers_them_then_429(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        first = await connector.get_filter_options("folder_ids", limit=20)
        tenant.fail["re:/v1\\.0/drives/.*"] = graph_error(429, "tooManyRequests", headers={"Retry-After": "30"})
        connector._picker_cache = folder_picker.PickerCache()

        status, _, headers = await route(connector, cursor=first.cursor)

        assert (status, headers.get("Retry-After")) == (429, "30")

    @pytest.mark.parametrize("failure", [
        httpx.ConnectError("connection refused"),
        graph_error(503, "serviceUnavailable"),
        graph_error(500, "generalException"),
    ], ids=["unreachable", "503", "500"])
    async def test_graph_down_answers_502_never_an_empty_list(self, tenant: Tenant, failure: object) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        tenant.fail["re:/v1\\.0/.*"] = failure

        status, detail, _ = await route(connector)

        assert status == 502 and "Could not reach" in detail

    async def test_a_refused_site_list_answers_403_for_the_app_permissions(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        tenant.fail["/v1.0/sites"] = graph_error(403, "accessDenied")
        tenant.fail["/v1.0/sites/root"] = graph_error(403, "accessDenied")

        status, detail, _ = await route(connector)

        assert status == 403 and "may not have the permissions" in detail

    async def test_a_revoked_token_answers_409_reconnect(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        tenant.fail["re:/v1\\.0/.*"] = graph_error(401, "InvalidAuthenticationToken")

        status, detail, _ = await route(connector)

        assert status == 409 and "Reconnect" in detail

    async def test_a_refused_sign_in_answers_409_saying_what_to_fix(
        self, tenant: Tenant, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        monkeypatch.setattr(connector.credential, "get_token", AsyncMock(side_effect=ClientAuthenticationError(
            "AADSTS7000222: The provided client secret keys for app are expired.")))
        connector._picker_cache = folder_picker.PickerCache()

        status, detail, _ = await route(connector)

        assert status == 409 and "AADSTS7000222" in detail
        assert "expired" not in detail or "secret" in detail

    async def test_saved_folders_are_labelled_now_and_deleted_ones_listed_missing(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        drive_id = tenant.sites[site_id(5)].drives[0]
        folder = next(i for i in tenant.folders_of(drive_id) if i.parent != "root")
        locked = next(i for i in tenant.folders_of(tenant.sites[site_id(3)].drives[0]))
        tenant.fail[f"/v1.0/drives/{locked.drive}/items/{locked.ident}"] = graph_error(403, "accessDenied")
        gone = f"{drive_id}:01GONE"
        typed_badly = "not a folder value"

        status, body, _ = await route(connector, ids=[f"{drive_id}:{folder.ident}", gone,
                                                      f"{locked.drive}:{locked.ident}", typed_badly])

        assert status == 200
        labels = {o["id"]: o["label"] for o in body["options"]}
        assert labels[f"{drive_id}:{folder.ident}"] == tenant.label(folder)
        assert labels[f"{locked.drive}:{locked.ident}"].endswith("(no access)")
        assert set(body["missing"]) == {gone, typed_badly}

    async def test_saved_labels_answer_an_outage_with_an_error(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        drive_id = tenant.sites[site_id(2)].drives[0]
        folder = tenant.folders_of(drive_id)[0]
        tenant.fail["re:/v1\\.0/.*"] = httpx.ConnectError("down")

        status, _, _ = await route(connector, ids=[f"{drive_id}:{folder.ident}"])

        assert status == 502


class TestSiblingReads:
    async def test_a_failed_saved_label_read_cancels_and_awaits_the_others(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cancelled = asyncio.Event()

        async def read(_connector: object, _reads: object, drive_id: str, _item_id: str) -> object:
            if drive_id == "d1":
                await asyncio.sleep(0)
                raise _api_error(401)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return None

        monkeypatch.setattr(folder_picker, "_read_folder", read)

        with pytest.raises(Exception) as raised:
            await folder_picker.folder_labels(MagicMock(rate_limiter=contextlib.nullcontext()), ["d1:a", "d2:b"])

        assert folder_picker._status(raised.value) == 401
        assert cancelled.is_set(), "the other read ended with the request"

    async def test_a_failed_site_read_in_search_cancels_and_awaits_the_others(
        self, tenant: Tenant, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        started: list[str] = []
        cancelled: list[str] = []

        async def read(_connector: object, _reads: object, ident: str) -> object:
            started.append(ident)
            if len(started) == 1:
                await asyncio.sleep(0)
                raise _api_error(401)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(ident)
                raise
            return None

        monkeypatch.setattr(folder_picker, "_read_site", read)

        with pytest.raises(Exception) as raised:
            await connector.get_filter_options("folder_ids", search="F0")

        assert folder_picker._status(raised.value) == 401
        assert len(started) > 1 and sorted(cancelled) == sorted(started[1:])


# ---- searching and typed values --------------------------------------------------------------------------------------


class TestSearch:
    async def test_search_offers_folders_named_so_the_sync_reaches_sorted_so_pages_never_overlap(
        self, tenant: Tenant,
    ) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        expected = {k: v for k, v in tenant.reachable().items()
                    if any(w.startswith("f1") for w in v.split(" (")[0].split("/")[-1].lower().split("-"))}

        options, pages = await scroll(connector, search="F1", limit=4)

        ids = [value for value, _ in options]
        assert len(ids) == len(set(ids))
        assert dict(options) == expected
        body = tenant.search_bodies[0]
        assert body["query"]["queryString"] == (
            "filename:F1* AND IsContainer:true AND contentclass:STS_ListItem_DocumentLibrary")
        assert body["sortProperties"] == [{"name": "DocId", "isDescending": False}]
        assert body["region"] == "NAM" and body["entityTypes"] == ["driveItem"]
        assert len(pages) > 1

    async def test_search_leaves_out_site_assets_onedrive_and_filtered_sites(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        set_filters(connector, site_ids=site_filter("not_in", site_id(3)))

        notebooks, _ = await scroll(connector, search="Notebook")
        private, _ = await scroll(connector, search="Private")
        loop, _ = await scroll(connector, search="Loop")
        site3 = await scroll(connector, search="F0")

        assert [label for _, label in notebooks] == ["Team notebook (Documents · site6)"]
        assert private == [] and loop == []
        assert not any("site3)" in label for _, label in site3[0])

    async def test_search_hits_from_more_sites_than_a_page_can_read_are_offered_over_several_pages(
        self, tenant: Tenant,
    ) -> None:
        tenant.add_root()
        expected = {}
        for n in range(2, 62):
            drive = tenant.add_drive(tenant.add_site(n, f"site{n}"), "Documents")
            folder = tenant.add_folder(drive, f"Alpha {n}")
            expected[f"{drive.ident}:{folder.ident}"] = f"Alpha {n} (Documents · site{n})"
        connector = await connector_for(tenant)

        options, pages = await scroll(connector, search="Alpha", limit=100, tenant=tenant)

        assert dict(options) == expected and len(options) == len(expected)
        assert pages[0].options, "the first page offers the hits whose sites it could read"
        assert max(p.calls for p in pages) <= folder_picker.PAGE_GRAPH_CALLS

    async def test_search_text_is_quoted_away_from_kql(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)

        await connector.get_filter_options("folder_ids", search='F1" OR path:* (x)')
        empty = await connector.get_filter_options("folder_ids", search='"()*:')

        assert tenant.search_bodies[0]["query"]["queryString"].startswith(
            "filename:F1* AND filename:OR* AND filename:path* AND filename:x*")
        assert empty.options == [] and not empty.has_more


class TestTyped:
    async def test_a_typed_folder_id_is_read_directly(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        drive_id = tenant.sites[site_id(2)].drives[0]
        folder = tenant.folders_of(drive_id)[0]

        page = await connector.get_filter_options("folder_ids", search=f"  {drive_id}:{folder.ident} ")

        assert [(o.id, o.label) for o in page.options] == [(f"{drive_id}:{folder.ident}", tenant.label(folder))]
        assert tenant.search_bodies == [] and page.has_more is False

    async def test_a_typed_id_of_a_folder_the_sync_never_reaches_gives_no_option(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        assets = tenant.drives[tenant.sites[site_id(2)].hidden_drives[0]]
        hidden = tenant.folders_of(assets.ident)[0]
        drive_id = tenant.sites[site_id(2)].drives[0]
        a_file = next(i for i in tenant.items.values() if i.drive == drive_id and not i.folder)

        for typed in (f"{assets.ident}:{hidden.ident}", f"{drive_id}:{a_file.ident}", f"{drive_id}:01GONE"):
            page = await connector.get_filter_options("folder_ids", search=typed)
            assert page.options == [], typed

    async def test_a_typed_link_is_read_through_its_stored_library(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        db = FakeRecordsDb()
        connector = await connector_for(tenant, db)
        drive = tenant.drives[tenant.sites[site_id(5)].drives[0]]
        folder = next(i for i in tenant.folders_of(drive.ident) if i.parent != "root")
        db.record_groups[drive.ident] = RecordGroup(
            id="rg", external_group_id=drive.ident, name="Documents", group_type=RecordGroupType.DRIVE,
            connector_name="SHAREPOINT ONLINE", connector_id=CONNECTOR_ID, web_url=drive.web_url,
        )
        tenant.on("GET", f"/v1.0/drives/{drive.ident}/root:/{tenant.path(folder)}", tenant._item(folder))

        page = await connector.get_filter_options("folder_ids", search=f"{drive.web_url}/{tenant.path(folder)}")

        assert [(o.id, o.label) for o in page.options] == [(f"{drive.ident}:{folder.ident}", tenant.label(folder))]

    async def test_a_typed_id_in_another_letter_case_is_offered_as_graph_names_it(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        drive_id = tenant.sites[site_id(2)].drives[0]
        folder = tenant.folders_of(drive_id)[0]
        tenant.fail[f"/v1.0/drives/{drive_id.upper()}/items/{folder.ident.lower()}"] = json_response(tenant._item(folder))

        page = await connector.get_filter_options("folder_ids", search=f"{drive_id.upper()}:{folder.ident.lower()}")

        assert [o.id for o in page.options] == [f"{drive_id}:{folder.ident}"]

    async def test_a_typed_shortcut_gives_no_option_but_a_saved_one_is_still_labelled(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        drive_id = tenant.sites[site_id(6)].drives[0]
        shortcut = next(i for i in tenant.items.values() if i.drive == drive_id and i.remote)
        value = f"{drive_id}:{shortcut.ident}"

        page = await connector.get_filter_options("folder_ids", search=value)
        labels = await connector.get_filter_option_labels("folder_ids", [value])

        assert page.options == []
        assert [(o.id, o.label) for o in labels] == [(value, "Shortcut to elsewhere (Documents · site6)")]

    async def test_text_graph_refuses_as_an_id_gives_no_option_not_an_error(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)
        tenant.fail["/v1.0/drives/Q1/items/2026"] = graph_error(400, "invalidRequest")

        page = await connector.get_filter_options("folder_ids", search="Q1:2026")

        assert page.options == [] and page.has_more is False

    @pytest.mark.parametrize("link", [
        "https://[",
        "https://contoso.sharepoint.com:port/sites/eng/Shared%20Documents",
        "https://contoso.sharepoint.com/sites/other/Shared%20Documents/Specs",
        "https://contoso.sharepoint.com/:f:/s/eng/EabcDEF",
    ])
    async def test_a_link_that_names_no_stored_library_gives_no_option(self, tenant: Tenant, link: str) -> None:
        big_tenant(tenant)
        connector = await connector_for(tenant)

        page = await connector.get_filter_options("folder_ids", search=link)

        assert page.options == [] and tenant.graph_requests() == [] and tenant.search_bodies == []


class TestReadsAtOnce:
    async def test_no_more_reads_are_in_flight_than_the_bound(self) -> None:
        connector = MagicMock(rate_limiter=contextlib.nullcontext())
        reads = folder_picker._Reads(connector, folder_picker._Budget.start(60, 100))
        in_flight = peak = 0

        async def call(_config: object) -> int:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            for _ in range(3):
                await asyncio.sleep(0)
            in_flight -= 1
            return 1

        await asyncio.gather(*(reads(call) for _ in range(40)))

        assert peak == folder_picker.READS_AT_ONCE

    async def test_a_spent_call_budget_stops_the_page(self) -> None:
        connector = MagicMock(rate_limiter=contextlib.nullcontext())
        reads = folder_picker._Reads(connector, folder_picker._Budget.start(60, 2))

        async def call(_config: object) -> int:
            return 1

        await reads(call)
        await reads(call)
        with pytest.raises(folder_picker._OutOfCalls):
            await reads(call)



class TestPickerCache:
    def test_a_full_cache_drops_the_least_recently_used_entry_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(folder_picker, "CACHE_ENTRIES", 3)
        cache = folder_picker.PickerCache()
        for key in ("a", "b", "c"):
            cache.put(key, key)
        assert cache.get("a") == (True, "a")  # read again: now the most recently used

        cache.put("d", "d")

        assert cache.get("b") == (False, None)
        assert [cache.get(k) for k in ("a", "c", "d")] == [(True, "a"), (True, "c"), (True, "d")]


# ---- review fixes: resuming after a cut, a deletion or a refusal -----------------------------------------------------


def deep_library(tenant: Tenant) -> tuple[Any, list[str]]:
    """A library with a chain of folders deeper than the cursor keeps, and two folders after it at its top level."""
    tenant.add_root()
    drive = tenant.add_drive(tenant.add_site(2, "deep"), "Documents")
    chain, parent = [], "root"
    for level in range(folder_picker.CURSOR_FOLDER_LEVELS + 8):
        folder = tenant.add_folder(drive, f"a{level:02d}", parent)
        tenant.add_folder(drive, f"a{level:02d}-leaf", parent)
        chain.append(folder.ident)
        parent = folder.ident
    tenant.add_folder(drive, "b-after")
    tenant.add_folder(drive, "c-after")
    return drive, chain


async def scroll_breaking_the_oldest_kept_folder(
    connector: SharePointConnector, tenant: Tenant, drive: Any, break_it: Any,  # noqa: ANN401
) -> list[tuple[str, str]]:
    """Scroll three folders a page; once a cursor has left folder levels out, ``break_it`` is called with the
    oldest folder the cursor kept (the one whose parent must be read to go back up)."""
    options: list[tuple[str, str]] = []
    cursor, broken = None, False
    for _ in range(200):
        page = await connector.get_filter_options("folder_ids", limit=3, cursor=cursor)
        options += [(o.id, o.label) for o in page.options]
        if not page.has_more:
            return options
        assert page.cursor and page.cursor != cursor
        cursor = page.cursor
        frames = folder_picker._decode(cursor)["st"]
        library = next((i for i, f in enumerate(frames) if f["k"] == "d"), None)
        if not broken and library is not None and frames[library].get("c") == 1:
            break_it(frames[library + 1]["i"])
            connector._picker_cache = folder_picker.PickerCache()
            broken = True
    raise AssertionError("the scroll never ended")


class TestTrimmedCursorRecovery:
    async def test_a_deleted_oldest_kept_folder_leaves_the_rest_of_the_library_reachable(self, tenant: Tenant) -> None:
        drive, _ = deep_library(tenant)
        connector = await connector_for(tenant)
        removed: list[str] = []

        def delete(ident: str) -> None:
            removed.append(ident)
            tenant.remove(drive.ident, ident)

        options = await scroll_breaking_the_oldest_kept_folder(connector, tenant, drive, delete)

        labels = [label for _, label in options]
        ids = [value for value, _ in options]
        assert removed and len(ids) == len(set(ids)), "no folder twice"
        assert "b-after (Documents · deep)" in labels and "c-after (Documents · deep)" in labels

    async def test_a_refused_oldest_kept_folder_does_not_stall_the_library(self, tenant: Tenant) -> None:
        drive, _ = deep_library(tenant)
        connector = await connector_for(tenant)

        def refuse(ident: str) -> None:
            tenant.fail[f"/v1.0/drives/{drive.ident}/items/{ident}/children"] = graph_error(403, "accessDenied")
            tenant.fail[f"/v1.0/drives/{drive.ident}/items/{ident}"] = graph_error(403, "accessDenied")

        options = await scroll_breaking_the_oldest_kept_folder(connector, tenant, drive, refuse)

        labels = [label for _, label in options]
        ids = [value for value, _ in options]
        assert len(ids) == len(set(ids)), "no folder twice"
        assert "b-after (Documents · deep)" in labels and "c-after (Documents · deep)" in labels

    async def test_a_throttled_parent_lookup_still_answers_the_throttle(self, tenant: Tenant) -> None:
        drive, _ = deep_library(tenant)
        connector = await connector_for(tenant)

        def throttle(ident: str) -> None:
            tenant.fail[f"/v1.0/drives/{drive.ident}/items/{ident}/children"] = graph_error(403, "accessDenied")
            tenant.fail[f"/v1.0/drives/{drive.ident}/items/{ident}"] = graph_error(
                429, "tooManyRequests", headers={"Retry-After": "30"})

        with pytest.raises(folder_picker.PickerThrottled):
            await scroll_breaking_the_oldest_kept_folder(connector, tenant, drive, throttle)


class TestRestoredSubsites:
    @staticmethod
    def refuse_expanded_subsites(tenant: Tenant, site: str) -> None:
        path = f"/v1.0/sites/{site}"

        def answer(request: httpx.Request) -> httpx.Response:
            if "sites(" in tenant.query(request).get("$expand", ""):
                return graph_error(400, "BadRequest")
            return tenant._answer(request, path)

        tenant.fail[path] = answer

    async def test_a_cursor_through_a_site_whose_subsites_are_listed_alone_resumes(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        self.refuse_expanded_subsites(tenant, site_id(5))
        connector = await connector_for(tenant)

        options, _ = await scroll(connector, limit=7)

        assert dict(options) == tenant.reachable()

    async def test_a_cursor_under_a_site_whose_own_subsite_listing_lacks_it_restarts(self, tenant: Tenant) -> None:
        big_tenant(tenant)
        self.refuse_expanded_subsites(tenant, site_id(5))
        connector = await connector_for(tenant)
        fresh = await connector.get_filter_options("folder_ids", limit=20)
        key = folder_picker._query_key("b", [], 20, folder_picker._Scope.of(connector, _no_filters()))
        drive = tenant.sites[site_id(3)].drives[0]
        stack = [folder_picker._Frame("t", after=site_id(5)),
                 folder_picker._Frame("s", site_id(5), phase=1, after=site_id(3)),
                 folder_picker._Frame("s", site_id(3)), folder_picker._Frame("d", drive)]
        cursor = folder_picker._encode({"v": 2, "m": "b", "k": key, "st": [f.to_json() for f in stack]})
        tenant.requests.clear()

        page = await connector.get_filter_options("folder_ids", limit=20, cursor=cursor)

        assert [o.id for o in page.options] == [o.id for o in fresh.options]
        assert not [r for r in tenant.requests if f"/drives/{drive}/" in r.url.path]


class TestReviewBudget:
    async def test_a_throttle_whose_retry_lost_its_call_to_a_sibling_answers_the_throttle(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reads = folder_picker._Reads(MagicMock(rate_limiter=contextlib.nullcontext()),
                                     folder_picker._Budget.start(60, 2))

        async def sibling_spends_the_last_call(_delay: float, *_: object) -> None:
            reads.budget.calls_left = 0

        monkeypatch.setattr(folder_picker, "asyncio", types.SimpleNamespace(
            **{**vars(folder_picker.asyncio), "sleep": sibling_spends_the_last_call}))

        async def throttled(_config: object) -> int:
            raise _api_error(429, {"Retry-After": "2"})

        with pytest.raises(folder_picker.PickerThrottled) as raised:
            await reads(throttled)

        assert raised.value.retry_after_seconds == 2.0

    async def test_a_throttle_whose_retry_ran_out_of_time_answers_the_throttle(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reads = folder_picker._Reads(MagicMock(rate_limiter=contextlib.nullcontext()),
                                     folder_picker._Budget.start(60, 5))

        async def the_wait_outlasts_the_page(_delay: float, *_: object) -> None:
            # Waiting for the throttle (or for a free read slot after it) took the rest of the page's time.
            reads.budget.deadline = folder_picker._now() - 1

        monkeypatch.setattr(folder_picker, "asyncio", types.SimpleNamespace(
            **{**vars(folder_picker.asyncio), "sleep": the_wait_outlasts_the_page}))
        calls = 0

        async def throttled(_config: object) -> int:
            nonlocal calls
            calls += 1
            raise _api_error(429, {"Retry-After": "2"})

        with pytest.raises(folder_picker.PickerThrottled) as raised:
            await reads(throttled)

        assert raised.value.retry_after_seconds == 2.0
        assert calls == 1, "no retry is sent once the page's time is spent"

    async def test_a_library_list_longer_than_one_request_goes_on_where_it_stopped(self) -> None:
        connector = MagicMock(rate_limiter=contextlib.nullcontext())
        connector._picker_cache = folder_picker.PickerCache()
        site = connector.client.sites.by_site_id.return_value
        pages, per_page = 12, 100

        def drive(n: int) -> Any:  # noqa: ANN401
            return types.SimpleNamespace(id=f"drive-{n:05d}", name=f"L{n}", web_url=f"https://x/L{n}")

        site.with_url.return_value.get = AsyncMock(return_value=types.SimpleNamespace(
            id=site_id(2), display_name="s", name="s", web_url=f"{TENANT_URL}/sites/s",
            drives=[drive(n) for n in range(folder_picker.EXPANDED_CAP)], sites=[]))
        read: list[int] = []

        def page(url: str) -> Any:  # noqa: ANN401
            n = int(parse_qs(urlparse(url).query).get("$skiptoken", ["0"])[0])

            async def get(_config: object) -> Any:  # noqa: ANN401
                read.append(n)
                link = f"https://graph.microsoft.com/v1.0/sites/s/drives?$skiptoken={n + 1}" if n + 1 < pages else None
                return types.SimpleNamespace(value=[drive(n * per_page + i) for i in range(per_page)],
                                             odata_next_link=link)

            return types.SimpleNamespace(get=get)

        site.drives.with_url.side_effect = page
        found = None
        for _ in range(6):
            reads = folder_picker._Reads(connector, folder_picker._Budget.start(60, 5))
            try:
                found = await folder_picker._read_site(connector, reads, site_id(2))
                break
            except folder_picker._OutOfCalls:
                continue

        assert found is not None, "later requests reach the listing's later pages"
        assert len(found.libraries) == pages * per_page
        assert sorted(read) == list(range(pages)), "each page is read once"

    async def test_a_library_list_read_whole_is_kept_when_the_subsite_list_after_it_is_cut_short(self) -> None:
        connector = MagicMock(rate_limiter=contextlib.nullcontext())
        connector._picker_cache = folder_picker.PickerCache()
        site = connector.client.sites.by_site_id.return_value
        cap = folder_picker.EXPANDED_CAP

        def drive(n: int) -> Any:  # noqa: ANN401
            return types.SimpleNamespace(id=f"drive-{n:05d}", name=f"L{n}", web_url=f"https://x/L{n}")

        def sub(n: int) -> Any:  # noqa: ANN401
            return types.SimpleNamespace(id=f"sub-{n:05d}", display_name=f"S{n}", name=f"S{n}",
                                         web_url=f"{TENANT_URL}/sites/s/S{n}")

        # Both expansions are full, so both lists are read on their own, two pages each.
        site.with_url.return_value.get = AsyncMock(return_value=types.SimpleNamespace(
            id=site_id(2), display_name="s", name="s", web_url=f"{TENANT_URL}/sites/s",
            drives=[drive(n) for n in range(cap)], sites=[sub(n) for n in range(cap)]))
        read: list[str] = []

        def listing(kind: str, make: Any) -> Any:  # noqa: ANN401
            def page(url: str) -> Any:  # noqa: ANN401
                n = int(parse_qs(urlparse(url).query).get("$skiptoken", ["0"])[0])

                async def get(_config: object) -> Any:  # noqa: ANN401
                    read.append(f"{kind}{n}")
                    link = f"https://graph.microsoft.com/v1.0/sites/s/{kind}?$skiptoken={n + 1}" if n == 0 else None
                    return types.SimpleNamespace(value=[make(n * 100 + i) for i in range(100)], odata_next_link=link)

                return types.SimpleNamespace(get=get)
            return page

        site.drives.with_url.side_effect = listing("drives", drive)
        site.sites.with_url.side_effect = listing("sites", sub)

        # The first request: the site read and both library pages, then no call is left for the subsites.
        with pytest.raises(folder_picker._OutOfCalls):
            await folder_picker._read_site(connector, folder_picker._Reads(connector, folder_picker._Budget.start(60, 3)),
                                           site_id(2))
        # The next, with as many calls: the site read and both subsite pages; the libraries are not read again.
        found = await folder_picker._read_site(
            connector, folder_picker._Reads(connector, folder_picker._Budget.start(60, 3)), site_id(2))

        assert found is not None and len(found.libraries) == 200 and len(found.subsites or ()) == 200
        assert sorted(read) == ["drives0", "drives1", "sites0", "sites1"], "each page is read once"

    async def test_the_first_search_hit_keeps_a_call_for_its_site_read_without_subsites(
        self, tenant: Tenant, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Each read yields to the loop a few times, as a network read does, so reads started together interleave.
        read = folder_picker._Reads._limited

        async def network_read(self: Any, call: Any) -> Any:  # noqa: ANN401
            for _ in range(5):
                await asyncio.sleep(0)
            return await read(self, call)

        monkeypatch.setattr(folder_picker._Reads, "_limited", network_read)
        tenant.add_root()
        expected = {}
        for n in range(2, 50):
            drive = tenant.add_drive(tenant.add_site(n, f"site{n}"), "Documents")
            folder = tenant.add_folder(drive, f"Alpha {n}")
            expected[f"{drive.ident}:{folder.ident}"] = f"Alpha {n} (Documents · site{n})"
        TestRestoredSubsites.refuse_expanded_subsites(tenant, site_id(2))
        connector = await connector_for(tenant)

        options, pages = await scroll(connector, search="Alpha", limit=100, tenant=tenant)

        assert pages[0].options and pages[0].options[0].label == "Alpha 2 (Documents · site2)"
        assert dict(options) == expected
        assert max(p.calls for p in pages) <= folder_picker.PAGE_GRAPH_CALLS
