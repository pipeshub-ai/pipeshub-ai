"""An active listing may put apps (connectors and collections) before its other rows, through ``KnowledgeHubListing.app_ids``.

Against the real ``KnowledgeHubService`` with only the graph provider faked: the rows come from the hub's ROOT read over the listing's ids inside the viewer's gate (never
from a search, which lists what lies below the apps), every filter reaches that read, a connection limit keeps whole apps only, the apps are a phase of their own in the cursor
(resumed by key, never by offset), the search follows from its first row, a listing that names no apps changes nothing, and a listing that leads with apps never answers 422.
"""
from __future__ import annotations

import base64
import contextlib
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import edition_services
from app.connectors.sources.localKB.api import knowledge_hub_router as R
from app.connectors.sources.localKB.handlers.kh_bounded import decode_bounded_cursor
from app.connectors.sources.localKB.handlers.kh_listing_ext import (
    LEADING_APPS_MAX,
    NO_LISTING,
    KnowledgeHubListing,
    NamedSet,
    listing_unavailable,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.modules.retrieval.selection_scope import NamedNode
from app.utils.kh_cursor import derive_cursor_secret

SECRET = derive_cursor_secret("test-secret")
ORG = "o1"
N = 40
RECORDS = [{"id": f"r{i:03d}", "name": f"n{i:03d}", "nodeType": "record", "sortKey": f"n{i:03d}", "nullRank": 0, "origin": "COLLECTION",
            "createdAt": 1, "updatedAt": 2, "hasChildren": False} for i in range(N)]
ADMITTED_RECORDS = {r["id"] for i, r in enumerate(RECORDS) if i % 10 == 0}            # 4 search rows
ARGS: dict[str, Any] = {"parent_id": None, "parent_type": None, "only_containers": False, "page": 1, "limit": 3, "sort_by": "name", "sort_order": "asc", "q": None,
                        "node_types": "app,recordGroup,folder", "record_types": None, "origins": None, "connector_ids": None, "indexing_status": None,
                        "created_at": None, "updated_at": None, "size": None, "flattened": None, "include": None, "cursor": None}


def app_row(key: str, *, name: str | None = None) -> dict[str, Any]:
    name = key if name is None else name
    return {"id": key, "name": name, "nodeType": "app", "sortKey": name, "nullRank": 0, "origin": "CONNECTOR", "connector": "X", "connectorId": key,
            "createdAt": 1, "updatedAt": 2, "hasChildren": True}


class Listing(KnowledgeHubListing):
    """An active listing that names ``ids`` as its leading apps and admits the app rows in ``admit_apps`` and the records in ``ADMITTED_RECORDS``."""

    active = True

    def __init__(self, ids: list[str], admit_apps: set[str] | None = None) -> None:
        self.ids, self.admit_apps = ids, admit_apps
        self.asked: list[Any] = []

    def canonical(self, params: Any) -> str | None:  # noqa: ANN401
        return params.get("k")

    async def prepare(self, ext: str) -> object:
        return {}

    def boundary(self):  # noqa: ANN201
        return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def scope(self, prepared: object):  # noqa: ANN201
        yield

    def deadline_seconds(self) -> float:
        return 50.0

    async def admits(self, items: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(i.id for i in items if (i.id in ADMITTED_RECORDS if str(i.nodeType) != "app" else (self.admit_apps is None or i.id in self.admit_apps)))

    async def app_ids(self, prepared: object, gate: Any) -> list[str]:  # noqa: ANN401
        self.asked.append((await gate()).access["gated_app_ids"])
        return list(self.ids)

    def unavailable(self) -> HTTPException:
        return listing_unavailable()


class World:
    """The graph provider: the root read answers app rows over the ids it is asked about, the connector page answers the records."""

    def __init__(self, apps: dict[str, dict[str, Any]], gated: list[str]) -> None:
        self.apps, self.gated = apps, gated
        self.root_calls: list[dict[str, Any]] = []
        self.search_calls = 0

    def root(self, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        self.root_calls.append(kw)
        rows = [self.apps[i] for i in kw["user_app_ids"] if i in self.apps]
        rows.sort(key=lambda r: (r["sortKey"], r["id"]), reverse=kw["sort_dir"] == "DESC")
        return {"partitions": [{"rows": rows, "hasMore": False, "total": len(rows), "ids": [], "counts": None}], "scope": None}

    def page(self, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        self.search_calls += 1
        after = kw.get("after")
        start = 0
        if after:
            start = next((i for i, r in enumerate(RECORDS) if (r["sortKey"], r["id"]) > (after["sortKey"], after["id"])), N)
        rows = RECORDS[start:start + kw["limit"]]
        return {"rows": rows, "hasMore": start + len(rows) < N, "total": N, "counts": None, "scope": {"admitted": True, "currentNode": None, "parentNode": None, "breadcrumbs": []}}


def make_service(world: World) -> KnowledgeHubService:
    log = logging.getLogger("kh_leading_apps")
    log.setLevel(logging.CRITICAL)
    graph = AsyncMock()
    graph.get_user_by_user_id.return_value = {"_key": "uk1"}
    graph.get_knowledge_hub_access_context_v2.return_value = {"grantee_ids": ["uk1"], "gated_app_ids": list(world.gated)}
    graph.get_knowledge_hub_access_v3.return_value = {"grantee_ids": ["uk1"], "gated_app_ids": list(world.gated), "by_connector": {a: [] for a in world.gated}}
    graph.get_hidden_app_ids.return_value = []
    graph.get_knowledge_hub_root_nodes_v2.side_effect = lambda **kw: world.root(**kw)
    graph.get_knowledge_hub_connector_page_v3.side_effect = lambda **kw: world.page(**kw)
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "test-secret"}
    return KnowledgeHubService(logger=log, graph_provider=graph, config_service=config)


def req() -> MagicMock:
    r = MagicMock()
    r.state.user = {"userId": "u1", "orgId": ORG, "role": "member"}
    r.app.state.graph_provider = MagicMock()
    r.query_params = {"k": "1"}
    return r


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "ids_outside_connection", AsyncMock(return_value=set()))
    monkeypatch.setattr(R, "refuse_outside_connection", AsyncMock())


async def ask(world: World, listing: Any, **over: Any) -> Any:  # noqa: ANN401
    service = make_service(world)
    factory = AsyncMock(return_value=listing)
    with patch.object(edition_services, "knowledge_hub_listing", factory):
        return await R._handle_get_nodes(request=req(), knowledge_hub_service=service, **{**ARGS, **over})


async def walk(world: World, listing: Any, **over: Any) -> tuple[list[str], list[Any]]:  # noqa: ANN401
    ids: list[str] = []
    pages: list[Any] = []
    cursor = None
    for _ in range(60):
        page = await ask(world, listing, cursor=cursor, **over)
        pages.append(page)
        ids += [i.id for i in page.items]
        cursor = page.pagination.nextCursor
        if not cursor:
            return ids, pages
    raise AssertionError("the walk did not end")


def apps_world(n: int = 5, *, gated: list[str] | None = None) -> World:
    apps = {f"app{i}": app_row(f"app{i}") for i in range(n)}
    return World(apps, gated if gated is not None else list(apps))


def body(token: str) -> dict:
    raw = token[5:]
    return json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))


def tok(payload: dict) -> str:
    return "lim1." + base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")


class TestTheApps:
    async def test_apps_come_first_in_the_requests_order_then_the_search_rows_each_once(self) -> None:
        world = apps_world(5)
        ids, pages = await walk(world, Listing([f"app{i}" for i in range(5)]))
        assert ids == [f"app{i}" for i in range(5)] + sorted(ADMITTED_RECORDS)
        assert len(ids) == len(set(ids))
        assert [body(p.pagination.nextCursor)["m"] for p in pages if p.pagination.nextCursor] == ["apps", "search", "search"][:len([p for p in pages if p.pagination.nextCursor])]

    async def test_the_rows_come_from_the_root_read_and_never_from_a_search(self) -> None:
        world = apps_world(2)
        page = await ask(world, Listing(["app0", "app1"]))
        assert world.root_calls and [i.id for i in page.items][:2] == ["app0", "app1"]
        assert world.root_calls[0]["user_app_ids"] == ["app0", "app1"] and world.root_calls[0]["node_types"] == ["app", "recordGroup", "folder"]

    async def test_a_descending_order_reaches_the_root_read(self) -> None:
        world = apps_world(3)
        page = await ask(world, Listing(["app0", "app1", "app2"]), sort_order="desc", limit=10)
        assert [i.id for i in page.items][:3] == ["app2", "app1", "app0"] and world.root_calls[0]["sort_dir"] == "DESC"

    async def test_a_page_filled_by_apps_alone_reads_no_search_and_says_more_follows(self) -> None:
        world = apps_world(5)
        page = await ask(world, Listing([f"app{i}" for i in range(5)]))
        assert [i.id for i in page.items] == ["app0", "app1", "app2"] and world.search_calls == 0
        assert page.pagination.hasNext and body(page.pagination.nextCursor)["m"] == "apps" and page.filters.applied is not None

    async def test_the_last_app_ending_the_page_exactly_hands_on_to_the_search_from_its_first_row(self) -> None:
        world = apps_world(3)
        first = await ask(world, Listing(["app0", "app1", "app2"]))
        assert [i.id for i in first.items] == ["app0", "app1", "app2"] and first.pagination.hasNext
        cursor = body(first.pagination.nextCursor)
        assert cursor["m"] == "search" and cursor["ph"] == 1 and cursor.get("c") is None
        second = await ask(world, Listing(["app0", "app1", "app2"]), cursor=first.pagination.nextCursor)
        assert second.items[0].id == "r000"

    async def test_no_tagged_apps_is_the_search_alone_with_the_marker_on_its_cursors(self) -> None:
        world = World({}, ["app0"])
        ids, pages = await walk(world, Listing([]))
        assert ids == sorted(ADMITTED_RECORDS)
        assert all(body(p.pagination.nextCursor).get("ph") == 1 for p in pages if p.pagination.nextCursor)

    async def test_an_app_the_listing_does_not_admit_is_not_listed(self) -> None:
        world = apps_world(3)
        ids, _ = await walk(world, Listing(["app0", "app1", "app2"], admit_apps={"app1"}))
        assert ids[0] == "app1" and "app0" not in ids and "app2" not in ids

    async def test_the_root_read_is_given_every_filter_the_request_sent(self) -> None:
        world = apps_world(1)
        await ask(world, Listing(["app0"]), q="ab", origins="COLLECTION", record_types="FILE", indexing_status="COMPLETED", size="gte:1",
                  connector_ids="app0", created_at="gte:1", updated_at="lte:9", only_containers=True)
        call = world.root_calls[0]
        assert call["search_query"] == "ab" and call["origins"] == ["COLLECTION"] and call["record_types"] == ["FILE"]
        assert call["indexing_status"] == ["COMPLETED"] and call["size"] == {"gte": 1} and call["connector_ids"] == ["app0"]
        assert call["created_at"] == {"gte": 1} and call["updated_at"] == {"lte": 9} and call["only_containers"] is True and "author_ids" in call

    async def test_the_filters_of_the_root_read_are_those_of_the_hubs_own_root_listing(self) -> None:
        world = apps_world(1)
        service = make_service(world)
        await service.get_nodes(user_id="u1", org_id=ORG, parent_id=None, limit=5, flattened=False, sort_by="name", sort_order="asc")
        root_keys = set(world.root_calls[0])
        world.root_calls.clear()
        gate = await service.named_gate("u1", ORG, within_app_ids=None, connector_ids=None)
        await service.root_app_rows("u1", ORG, gate, ["app0"], sort_by="name", sort_order="asc")
        assert set(world.root_calls[0]) >= root_keys - {"after", "include_ids"} - {k for k in root_keys if k not in world.root_calls[0]} and set(world.root_calls[0]) == root_keys

    async def test_the_row_is_byte_identical_to_the_same_app_at_the_hub_root(self) -> None:
        world = apps_world(2)
        service = make_service(world)
        root = await service.get_nodes(user_id="u1", org_id=ORG, parent_id=None, limit=5, flattened=False, sort_by="name", sort_order="asc")
        gate = await service.named_gate("u1", ORG, within_app_ids=None, connector_ids=None)
        rows = await service.root_app_rows("u1", ORG, gate, ["app0", "app1"], sort_by="name", sort_order="asc")
        assert [r.model_dump() for r in rows] == [r.model_dump() for r in root.items]


class TestTheViewersGate:
    async def test_an_app_the_gate_does_not_let_through_is_never_read(self) -> None:
        world = apps_world(2, gated=["app0"])
        ids, _ = await walk(world, Listing(["app0", "app1", "ghost"]))
        assert "app1" not in ids and "ghost" not in ids and world.root_calls[0]["user_app_ids"] == ["app0"]

    async def test_control_a_gate_that_lets_the_app_through_does_read_it(self) -> None:
        world = apps_world(2, gated=["app0", "app1"])
        await walk(world, Listing(["app0", "app1"]))
        assert world.root_calls[0]["user_app_ids"] == ["app0", "app1"]

    async def test_the_listing_is_handed_the_gated_ids_it_chooses_among(self) -> None:
        world = apps_world(2, gated=["app0"])
        listing = Listing([])
        await ask(world, listing)
        assert listing.asked == [["app0"]]

    async def test_a_listing_that_writes_into_its_gate_does_not_widen_what_the_server_reads(self) -> None:
        world = apps_world(2, gated=["app0"])

        class Writes(Listing):
            async def app_ids(self, prepared: object, gate: Any) -> list[str]:  # noqa: ANN401
                (await gate()).access["gated_app_ids"].append("app1")    # a hook must not be able to grant itself access
                return ["app0", "app1"]

        ids, _ = await walk(world, Writes([]))
        assert "app1" not in ids and world.root_calls[0]["user_app_ids"] == ["app0"]

    async def test_a_named_hook_that_writes_into_its_gate_leaves_the_next_hooks_view_as_the_server_read_it(self) -> None:
        world = apps_world(2, gated=["app0"])

        class Writes(NamedListing):
            async def named_nodes(self, prepared: object, gate: Any) -> NamedSet:  # noqa: ANN401
                (await gate()).access["gated_app_ids"].append("app1")
                return NamedSet(self.nodes, False)

        listing = Writes([], [_named(1)])
        await ask(world, listing)
        assert listing.asked == [["app0"]]


class TestTheConnectionLimit:
    def _limited(self, monkeypatch: pytest.MonkeyPatch, whole: set[str], partial: set[str]) -> None:
        monkeypatch.setattr(R, "connection_limit", lambda user: {"apps": ["x"]})
        monkeypatch.setattr(R, "connection_apps", AsyncMock(return_value=(frozenset(whole), frozenset(partial))))

    async def test_an_app_the_limit_reaches_only_in_part_is_not_listed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._limited(monkeypatch, {"app0"}, {"app1"})
        world = apps_world(2)
        ids, _ = await walk(world, Listing(["app0", "app1"]))
        assert "app0" in ids and "app1" not in ids and world.root_calls[0]["user_app_ids"] == ["app0"]

    async def test_control_intersecting_with_whole_or_partial_would_list_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._limited(monkeypatch, {"app0", "app1"}, set())            # the same limit, if app1 were whole
        world = apps_world(2)
        ids, _ = await walk(world, Listing(["app0", "app1"]))
        assert "app1" in ids

    async def test_a_row_the_connection_check_refuses_is_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._limited(monkeypatch, {"app0", "app1"}, set())
        monkeypatch.setattr(R, "ids_outside_connection", AsyncMock(side_effect=lambda *a, **k: {"app1"} & set(a[-1])))
        world = apps_world(2)
        ids, _ = await walk(world, Listing(["app0", "app1"]))
        assert "app0" in ids and "app1" not in ids


class TestTheCursor:
    async def test_an_app_removed_between_pages_repeats_nothing_and_loses_no_other(self) -> None:
        world = apps_world(6)
        listing = Listing([f"app{i}" for i in range(6)])
        first = await ask(world, listing, limit=2)
        assert [i.id for i in first.items] == ["app0", "app1"]
        world.apps.pop("app1")                                         # the app the cursor ended on is gone
        second = await ask(world, listing, limit=2, cursor=first.pagination.nextCursor)
        assert [i.id for i in second.items] == ["app2", "app3"]

    async def test_an_app_added_before_the_position_is_not_repeated(self) -> None:
        world = apps_world(4)
        listing = Listing([f"app{i}" for i in range(4)] + ["app0a"])
        first = await ask(world, listing, limit=2)
        world.apps["app0a"] = app_row("app0a")                         # sorts before the page's end
        second = await ask(world, listing, limit=2, cursor=first.pagination.nextCursor)
        assert [i.id for i in second.items] == ["app2", "app3"]

    async def test_the_key_keeps_its_type_in_the_cursor(self) -> None:
        world = apps_world(4)
        first = await ask(world, Listing([f"app{i}" for i in range(4)]), limit=2, sort_by="updatedAt")
        assert body(first.pagination.nextCursor)["k"] == [2, "app1"]
        assert decode_bounded_cursor(first.pagination.nextCursor).key == (2, "app1")

    async def test_a_search_cursor_without_the_marker_resumes_in_the_search_phase_and_hands_out_no_app(self) -> None:
        # Issued before the leading apps existed: it is already in the search phase, and no app is put in front of a walk that has begun.
        from app.connectors.sources.localKB.handlers.kh_bounded import bound_key

        payload = {"m": "search", "n": 0, "c": None, "p": 1, "s": 0, "f": {"listing_ext": "1", "node_types": "app,folder"}, "t": 4_000_000_000, "o": [None, None], "b": bound_key(None)}
        legacy = await ask(apps_world(1), Listing(["app0"]), cursor=tok(payload))
        marked = await ask(apps_world(1), Listing(["app0"]), cursor=tok({**payload, "ph": 1}))
        assert legacy.success and "app0" not in [i.id for i in legacy.items] and [i.id for i in legacy.items] == [i.id for i in marked.items]
        assert legacy.items

    async def test_an_apps_cursor_that_does_not_carry_the_app_type_is_refused(self) -> None:
        from app.connectors.sources.localKB.handlers.kh_bounded import bound_key

        payload = {"m": "apps", "n": 2, "k": ["x", "app1"], "f": {"listing_ext": "1", "node_types": "folder"}, "t": 4_000_000_000, "o": [None, None], "b": bound_key(None)}
        with pytest.raises(HTTPException) as refused:
            await ask(apps_world(4), Listing(["app0"]), cursor=tok(payload))
        assert refused.value.status_code == 400

    async def test_a_search_cursor_that_claims_the_apps_were_handed_out_is_refused_when_apps_do_not_lead(self) -> None:
        from app.connectors.sources.localKB.handlers.kh_bounded import bound_key

        payload = {"m": "search", "n": 0, "ph": 1, "f": {"listing_ext": "1", "node_types": "folder"}, "t": 4_000_000_000, "o": [None, None], "b": bound_key(None)}
        with pytest.raises(HTTPException) as refused:
            await ask(apps_world(1), Listing(["app0"]), cursor=tok(payload))
        assert refused.value.status_code == 400

    async def test_an_apps_cursor_below_a_parent_is_refused(self) -> None:
        world = apps_world(4)
        first = await ask(world, Listing([f"app{i}" for i in range(4)]), limit=2)
        with pytest.raises(HTTPException) as refused:
            await ask(world, Listing([]), limit=2, cursor=first.pagination.nextCursor, parent_id="33333333-3333-4333-8333-333333333333", parent_type="recordGroup")
        assert refused.value.status_code == 400


class TestWhenAppsDoNotLead:
    async def test_a_request_that_does_not_name_the_app_type_reads_no_app(self) -> None:
        world = apps_world(2)
        listing = Listing(["app0", "app1"])
        ids, _ = await walk(world, listing, node_types="recordGroup,folder")
        assert ids == sorted(ADMITTED_RECORDS) and world.root_calls == [] and listing.asked == []

    async def test_a_request_with_no_node_types_reads_no_app(self) -> None:
        world = apps_world(2)
        ids, _ = await walk(world, Listing(["app0"]), node_types=None)
        assert ids == sorted(ADMITTED_RECORDS) and world.root_calls == []

    async def test_a_listing_that_names_no_apps_makes_no_root_read(self) -> None:
        world = apps_world(2)
        await ask(world, Listing([]))
        assert world.root_calls == []

    async def test_a_listing_with_no_hook_is_the_listing_it_was(self) -> None:
        world = apps_world(2)
        service = make_service(world)
        with patch.object(edition_services, "knowledge_hub_listing", AsyncMock(return_value=NO_LISTING)):
            page = await R._handle_get_nodes(request=req(), knowledge_hub_service=service, **{**ARGS, "node_types": "app"})
        direct = await make_service(world).get_nodes(
            user_id="u1", org_id=ORG, parent_id=None, parent_type=None, only_containers=False, page=1, limit=3, sort_by="name", sort_order="asc",
            q=None, node_types=["app"], record_types=None, origins=None, connector_ids=None, indexing_status=None, created_at=None, updated_at=None,
            size=None, flattened=None, include=None, cursor=None, author_ids=None, is_org_admin=False)
        assert [i.id for i in page.items] == [i.id for i in direct.items]
        assert not any("app_ids" in str(c) for c in world.root_calls)

    async def test_the_default_member_names_no_app(self) -> None:
        assert await NO_LISTING.app_ids(None, AsyncMock()) == ()


class TestTheCap:
    async def test_more_ids_than_the_most_is_cut_and_says_so(self) -> None:
        apps = {f"a{i:04d}": app_row(f"a{i:04d}") for i in range(LEADING_APPS_MAX + 1)}
        world = World(apps, list(apps))
        page = await ask(world, Listing(sorted(apps)), limit=10)
        assert page.pagination.totalCapped is True and len(world.root_calls[0]["user_app_ids"]) == LEADING_APPS_MAX

    async def test_an_exact_fit_is_not_capped(self) -> None:
        apps = {f"a{i:04d}": app_row(f"a{i:04d}") for i in range(LEADING_APPS_MAX)}
        page = await ask(World(apps, list(apps)), Listing(sorted(apps)), limit=LEADING_APPS_MAX + 10)
        assert page.pagination.totalCapped is False and len(page.items) == LEADING_APPS_MAX + len(ADMITTED_RECORDS)


class TestNever422:
    async def test_a_search_that_finds_nothing_in_its_budget_is_a_short_page_not_a_422_when_apps_lead(self) -> None:
        world = apps_world(1)

        def endless(**kw: Any) -> dict[str, Any]:  # noqa: ANN401
            after = kw.get("after")
            start = int(after["id"][1:]) + 1 if after else 0
            rows = [{**RECORDS[0], "id": f"x{i}", "name": f"x{i}", "sortKey": f"x{i:09d}"} for i in range(start, start + kw["limit"])]
            for r in rows:
                r["sortKey"] = r["id"]
            return {"rows": rows, "hasMore": True, "total": 10**6, "counts": None, "scope": {"admitted": True, "currentNode": None, "parentNode": None, "breadcrumbs": []}}

        world.page = endless  # type: ignore[method-assign]
        page = await ask(world, Listing(["app0"]))
        assert [i.id for i in page.items] == ["app0"] and page.pagination.hasNext

    async def test_a_request_that_names_the_app_type_but_gets_no_leading_app_keeps_the_422(self) -> None:
        # The listing supplied no app: nothing leads the page, so the answer to a search that finds nothing is the one it always was.
        world = World({}, ["app0"])

        def endless(**kw: Any) -> dict[str, Any]:  # noqa: ANN401
            after = kw.get("after")
            start = int(after["id"][1:]) + 1 if after else 0
            rows = [{**RECORDS[0], "id": f"x{i}", "name": f"x{i}", "sortKey": f"x{i}"} for i in range(start, start + kw["limit"])]
            return {"rows": rows, "hasMore": True, "total": 10**6, "counts": None, "scope": {"admitted": True, "currentNode": None, "parentNode": None, "breadcrumbs": []}}

        world.page = endless  # type: ignore[method-assign]
        with pytest.raises(HTTPException) as refused:
            await ask(world, Listing([]))
        assert refused.value.status_code == 422


class NamedListing(Listing):
    """A listing that also names nodes, so the request is read from them and not from a search."""

    def __init__(self, ids: list[str], nodes: list[NamedNode]) -> None:
        super().__init__(ids)
        self.nodes = nodes

    async def named_nodes(self, prepared: object, gate: Any) -> NamedSet:  # noqa: ANN401
        await gate()
        return NamedSet(self.nodes, False)


def _named(i: int) -> NamedNode:
    return NamedNode("records", f"r{i:03d}", {"recordName": f"n{i:03d}", "connectorId": "app0", "mimeType": "text/plain", "createdAtTimestamp": 1, "updatedAtTimestamp": 2})


class TestTheNamedPath:
    async def test_the_leading_apps_come_before_the_named_rows_and_the_page_is_exact(self) -> None:
        world = apps_world(2)
        listing = NamedListing(["app0", "app1"], [_named(i) for i in range(3)])
        ids, pages = await walk(world, listing, limit=2, node_types="app,record")
        assert ids == ["app0", "app1", "r000", "r001", "r002"] and world.search_calls == 0
        assert pages[0].pagination.totalItems == 5 and [body(p.pagination.nextCursor)["m"] for p in pages if p.pagination.nextCursor] == ["named", "named"]

    async def test_no_leading_apps_is_the_named_rows_alone(self) -> None:
        world = apps_world(2)
        ids, _ = await walk(world, NamedListing([], [_named(i) for i in range(3)]), limit=2, node_types="app,record")
        assert ids == ["r000", "r001", "r002"] and world.root_calls == []

    async def test_a_cut_list_of_apps_says_the_total_is_capped(self) -> None:
        apps = {f"a{i:04d}": app_row(f"a{i:04d}") for i in range(LEADING_APPS_MAX + 1)}
        world = World(apps, list(apps))
        page = await ask(world, NamedListing(sorted(apps), [_named(0)]), limit=5)
        assert page.pagination.totalCapped is True


class TestAForgedKey:
    @pytest.mark.parametrize("key,sort_by", [(["text", "app1"], "updatedAt"), ([5, "app1"], "name"), ([True, "app1"], "size"), ([[1], "app1"], "name")])
    async def test_a_key_of_the_wrong_kind_is_the_constant_400_and_logs_no_error(self, key: list, sort_by: str, caplog: pytest.LogCaptureFixture) -> None:
        from app.connectors.sources.localKB.handlers.kh_bounded import bound_key

        payload = {"m": "apps", "n": 1, "k": key, "f": {"listing_ext": "1", "node_types": "app,recordGroup,folder", "sort_by": sort_by},
                   "t": 4_000_000_000, "o": [None, None], "b": bound_key(None)}
        with caplog.at_level("ERROR"), pytest.raises(HTTPException) as refused:
            await ask(apps_world(4), Listing([f"app{i}" for i in range(4)]), limit=2, sort_by=sort_by, cursor=tok(payload))
        assert refused.value.status_code == 400 and not [r for r in caplog.records if r.levelname == "ERROR"]

    @pytest.mark.parametrize("key,sort_by", [(["app1", "app1"], "name"), ([5, "app1"], "updatedAt"), ([None, "app1"], "size")])
    async def test_a_key_of_the_right_kind_resumes(self, key: list, sort_by: str) -> None:
        from app.connectors.sources.localKB.handlers.kh_bounded import bound_key

        payload = {"m": "apps", "n": 1, "k": key, "f": {"listing_ext": "1", "node_types": "app,recordGroup,folder", "sort_by": sort_by},
                   "t": 4_000_000_000, "o": [None, None], "b": bound_key(None)}
        assert (await ask(apps_world(4), Listing([f"app{i}" for i in range(4)]), limit=2, sort_by=sort_by, cursor=tok(payload))).success


class TestCounts:
    async def test_a_page_of_apps_alone_does_not_claim_the_whole_answer(self) -> None:
        page = await ask(apps_world(5), Listing([f"app{i}" for i in range(5)]), include="counts")
        assert page.counts is None and page.pagination.hasNext

    async def test_the_page_that_exhausts_the_listing_counts_apps_and_search_rows(self) -> None:
        world = apps_world(2)
        page = await ask(world, Listing(["app0", "app1"]), include="counts", limit=100)
        assert page.counts is not None and page.counts.total == len(page.items) == 2 + len(ADMITTED_RECORDS)


def _many_apps() -> tuple[World, list[str]]:
    apps = {f"a{i:04d}": app_row(f"a{i:04d}") for i in range(LEADING_APPS_MAX + 1)}
    return World(apps, list(apps)), sorted(apps)


class TestACutListOfAppsStaysCut:
    async def test_the_pages_of_the_search_after_the_cut_apps_still_say_the_total_is_capped(self) -> None:
        world, ids = _many_apps()
        _, pages = await walk(world, Listing(ids), limit=LEADING_APPS_MAX // 2 + 1)
        assert [body(p.pagination.nextCursor)["m"] for p in pages if p.pagination.nextCursor] == ["apps", "search"]
        assert pages[-1].items and not pages[-1].pagination.hasNext and pages[-1].pagination.totalCapped is True

    async def test_the_cursor_carries_the_cut_only_when_there_was_one(self) -> None:
        world, ids = _many_apps()
        _, cut = await walk(world, Listing(ids), limit=LEADING_APPS_MAX // 2 + 1)
        assert any(body(p.pagination.nextCursor).get("cp") == 1 for p in cut if p.pagination.nextCursor and body(p.pagination.nextCursor)["m"] == "search")
        _, whole = await walk(apps_world(2), Listing(["app0", "app1"]), limit=2)
        assert not any("cp" in body(p.pagination.nextCursor) for p in whole if p.pagination.nextCursor)
        assert whole[-1].pagination.totalCapped is False

    async def test_no_count_claims_the_whole_answer_when_apps_were_left_out(self) -> None:
        world, ids = _many_apps()
        page = await ask(world, Listing(ids), limit=LEADING_APPS_MAX + 20, include="counts")
        assert page.pagination.totalCapped is True and not page.pagination.hasNext and page.counts is None

    async def test_a_named_page_does_not_count_when_apps_were_left_out(self) -> None:
        world, ids = _many_apps()
        page = await ask(world, NamedListing(ids, [_named(0)]), limit=LEADING_APPS_MAX + 20, include="counts")
        assert page.pagination.totalCapped is True and page.counts is None

    async def test_counts_stay_when_nothing_was_left_out(self) -> None:
        page = await ask(apps_world(2), Listing(["app0", "app1"]), limit=50, include="counts")
        assert page.counts is not None and page.counts.total == 2 + len(ADMITTED_RECORDS)


class TestTheAppOnlyPage:
    async def test_it_echoes_the_search_text_it_used(self) -> None:
        world = apps_world(5)
        page = await ask(world, Listing([f"app{i}" for i in range(5)]), q="app")
        assert world.search_calls == 0 and page.filters.applied.q == "app"


class TestOneGateForTheHooks:
    async def test_the_app_hook_and_the_named_hook_read_one_gate(self) -> None:
        reads = 0
        world = apps_world(2)
        seen: list[Any] = []

        class Both(NamedListing):
            async def named_nodes(self, prepared: object, gate: Any) -> NamedSet:  # noqa: ANN401
                seen.append(await gate())
                return await super().named_nodes(prepared, gate)

            async def app_ids(self, prepared: object, gate: Any) -> list[str]:  # noqa: ANN401
                seen.append(await gate())
                return await super().app_ids(prepared, gate)

        original = KnowledgeHubService.named_gate

        async def counted(self: Any, *a: Any, **kw: Any) -> Any:  # noqa: ANN401
            nonlocal reads
            reads += 1
            return await original(self, *a, **kw)

        with patch.object(KnowledgeHubService, "named_gate", counted):
            await ask(world, Both(["app0", "app1"], [_named(0)]), node_types="app,record")
        assert reads == 1 and len(seen) == 2 and seen[0] == seen[1] and seen[0] is not seen[1]    # one read; each hook gets its own copy

    async def test_a_gate_that_is_none_is_a_completed_answer_too(self) -> None:
        reads = 0
        world = apps_world(2)

        class Both(NamedListing):
            async def named_nodes(self, prepared: object, gate: Any) -> NamedSet:  # noqa: ANN401
                assert await gate() is None
                return NamedSet(None, False)

        async def none(self: Any, *a: Any, **kw: Any) -> None:  # noqa: ANN401
            nonlocal reads
            reads += 1

        with patch.object(KnowledgeHubService, "named_gate", none):
            await ask(world, Both(["app0"], [_named(0)]), node_types="app,record")
        assert reads == 1


class TestTheAppsLeaveBetweenPages:
    async def test_no_record_is_lost_when_the_apps_a_cursor_was_issued_in_are_gone(self) -> None:
        records = [_named(i) for i in range(6)]
        world = World({"app0": app_row("app0", name="zzz")}, ["app0"])         # sorts after every record
        first = await ask(world, NamedListing(["app0"], records), limit=1, node_types="app,record")
        assert [i.id for i in first.items] == ["app0"] and first.pagination.nextCursor
        gone = NamedListing([], records)                  # app0 was untagged in between
        ids: list[str] = []
        cursor = first.pagination.nextCursor
        for _ in range(20):
            page = await ask(world, gone, cursor=cursor, limit=1, node_types="app,record")
            ids += [i.id for i in page.items]
            cursor = page.pagination.nextCursor
            if not cursor:
                break
        assert ids == [f"r{i:03d}" for i in range(6)]


class TestNoPreviousPageIsClaimedWithoutACursor:
    async def test_every_page_of_the_walk_from_the_apps_to_the_search_says_previous_only_with_a_cursor(self) -> None:
        # The pages of a listing read in bounded steps go forward only: Previous is offered only when a cursor leads back.
        _, pages = await walk(apps_world(5), Listing([f"app{i}" for i in range(5)]), limit=2)
        assert len(pages) >= 4
        for page in pages:
            assert not page.pagination.hasPrev or page.pagination.prevCursor
