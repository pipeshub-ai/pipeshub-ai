"""The service's own cursor, lifted out of a bounded cursor an active listing issued, is no way around the listing.

The fake service keeps the service's real rules: it imports ``_reconcile_ext``, stamps ``ext`` into its cursor only when
given one, checks the age of a cursor that carries one unless the caller says it keeps the age itself
(``ext_age_by_caller``, passed only by the refill), and binds the cursor to its parent. The listing admits one row in 30.
"""

from __future__ import annotations

import base64
import contextlib
import json
import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app import edition_services
from app.connectors.sources.localKB.api import knowledge_hub_router as router
from app.connectors.sources.localKB.api.knowledge_hub_models import (
    KnowledgeHubNodesResponse,
    NodeItem,
    NodeType,
    OriginType,
    PaginationInfo,
)
from app.connectors.sources.localKB.handlers import knowledge_hub_service as svc
from app.connectors.sources.localKB.handlers.kh_listing_ext import (
    NO_LISTING,
    listing_unavailable,
)

PARENT = "33333333-3333-4333-8333-333333333333"
OTHER = "44444444-4444-4444-8444-444444444444"
ARGS: dict[str, Any] = {
    "parent_type": None, "only_containers": False, "page": 1, "limit": 20, "sort_by": "name", "sort_order": "asc", "q": None,
    "node_types": None, "record_types": None, "origins": None, "connector_ids": None, "indexing_status": None,
    "created_at": None, "updated_at": None, "size": None, "flattened": None, "include": None,
}
TAGGED = {f"r{i}" for i in range(0, 2000, 30)}
CLOCK = [time.time()]


class _Issued:
    def __init__(self, d: dict[str, Any]) -> None:
        self.filters = {"ext": d["ext"]} if d.get("ext") else {}
        self.d = d


class Service:
    config_service = None

    async def get_nodes(self, **kw: Any) -> KnowledgeHubNodesResponse:  # noqa: ANN401
        listing = kw.get("listing") or NO_LISTING
        try:
            cursor, issued = kw.get("cursor"), None
            if cursor:
                if not cursor.startswith("svc."):
                    raise svc.BrowseRequestError("Invalid cursor: not ours", 400)
                issued = _Issued(json.loads(base64.b64decode(cursor[4:])))
                if issued.d["parent"] != kw.get("parent_id"):
                    raise svc.BrowseRequestError("Invalid cursor: issued for a different location", 400)
                aged = CLOCK[0] - issued.d["iat"] > svc.EXT_CURSOR_MAX_AGE
                if issued.filters.get("ext") is not None and aged and not kw.get("ext_age_by_caller"):
                    raise svc.BrowseRequestError("Invalid cursor: expired", 400)
            ext = svc._reconcile_ext(url_ext=kw.get("ext"), outer_ext=kw.get("outer_ext"), cursor=issued, active=listing.active)
        except svc.BrowseRequestError as exc:
            return KnowledgeHubNodesResponse(success=False, error=exc.message, errorCode=exc.status_code)
        off = issued.d["off"] if issued else (kw["page"] - 1) * kw["limit"]
        rows = [f"r{i}" for i in range(off, min(off + kw["limit"], 2000))]
        nxt = off + len(rows)
        token = "svc." + base64.b64encode(
            json.dumps({"off": nxt, "ext": ext, "iat": CLOCK[0], "parent": kw.get("parent_id")}).encode()).decode()
        return KnowledgeHubNodesResponse(
            success=True,
            items=[NodeItem(id=r, name=r, nodeType=NodeType.RECORD, origin=OriginType.COLLECTION, createdAt=1, updatedAt=1,
                            hasChildren=False) for r in rows],
            pagination=PaginationInfo(limit=kw["limit"], totalItems=2000, hasNext=nxt < 2000, hasPrev=off > 0,
                                      nextCursor=token if nxt < 2000 else None),
        )

    async def cursor_ext(self, cursor: str | None, user_id: str, org_id: str) -> str | None:
        if not cursor or not cursor.startswith("svc."):
            return None
        return _Issued(json.loads(base64.b64decode(cursor[4:]))).filters.get("ext")


class Listing:
    def __init__(self, active: bool) -> None:
        self.active = active

    def canonical(self, params: Any) -> str | None:  # noqa: ANN401
        return params.get("k")

    async def prepare(self, ext: str) -> object:
        return {}

    def boundary(self):  # noqa: ANN201
        return contextlib.nullcontext()

    def scope(self, prepared: object):  # noqa: ANN201
        @contextlib.asynccontextmanager
        async def inside():  # noqa: ANN202
            yield

        return inside()

    def deadline_seconds(self) -> float:
        return 50.0

    async def admits(self, items: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(i.id for i in items if i.id in TAGGED)

    def unavailable(self) -> HTTPException:
        return listing_unavailable()


async def hook_on(params: Any, user_id: str, org_id: str, graph: Any, config: Any, *, cursor_ext: str | None = None) -> Listing:  # noqa: ANN401
    return Listing(active=bool(params.get("k")) or cursor_ext is not None)


async def hook_off(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
    return NO_LISTING


class Req:
    def __init__(self, params: dict[str, str]) -> None:
        self.state = type("S", (), {"user": {"userId": "u", "orgId": "o", "role": "member"}})()
        self.app = type("A", (), {"state": type("S", (), {"graph_provider": object()})()})()
        self.query_params = params


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router, "ids_outside_connection", AsyncMock(return_value=set()))
    monkeypatch.setattr(router, "refuse_outside_connection", AsyncMock())
    CLOCK[0] = time.time()
    monkeypatch.setattr(time, "time", lambda: CLOCK[0])


async def ask(hook: Any, params: dict[str, str], cursor: str | None, parent: str | None = PARENT) -> Any:  # noqa: ANN401
    with patch.object(edition_services, "knowledge_hub_listing", hook):
        return await router._handle_get_nodes(
            request=Req(params), knowledge_hub_service=Service(), cursor=cursor, parent_id=parent,
            **{**ARGS, "parent_type": "folder" if parent else None},
        )


async def _first_page() -> tuple[str, str]:
    page = await ask(hook_on, {"k": "1"}, None)
    lim1 = page.pagination.nextCursor
    body = json.loads(base64.urlsafe_b64decode(lim1[5:] + "=" * (-len(lim1[5:]) % 4)))
    return lim1, body["c"]


class TestLiftedInnerCursor:
    @pytest.mark.parametrize("later", [0, 1000])
    @pytest.mark.parametrize(("hook", "params", "parent"), [
        (hook_on, {"k": "1"}, PARENT),         # the tag param sent: a bounded cursor is the only way in
        (hook_on, {}, PARENT),                 # the filter dropped by the client
        (hook_off, {}, PARENT),                # the switch off
        (hook_off, {"k": "1"}, PARENT),
        (hook_on, {}, OTHER),                  # another parent
        (hook_on, {}, None),                   # the root
    ])
    async def test_a_lifted_service_cursor_is_a_400(self, hook: Any, params: dict, parent: str | None, later: int) -> None:  # noqa: ANN401
        _, inner = await _first_page()
        CLOCK[0] += later
        with pytest.raises(HTTPException) as refused:
            await ask(hook, params, inner, parent)
        assert refused.value.status_code == 400

    async def test_a_forced_old_service_cursor_is_refused_by_the_service_for_a_direct_request(self) -> None:
        _, inner = await _first_page()
        CLOCK[0] += 1000
        page = await Service().get_nodes(cursor=inner, parent_id=PARENT, listing=Listing(True), ext="1", page=1, limit=20)
        assert (page.success, page.errorCode) == (False, 400)

    async def test_the_bounded_cursor_resumes_with_the_same_params(self) -> None:
        lim1, _ = await _first_page()
        page = await ask(hook_on, {"k": "1"}, lim1)
        assert page.items and all(i.id in TAGGED for i in page.items)

    async def test_the_bounded_cursor_is_refused_when_the_switch_is_off_and_after_its_own_age(self) -> None:
        lim1, _ = await _first_page()
        with pytest.raises(HTTPException) as off:
            await ask(hook_off, {}, lim1)
        assert off.value.status_code == 400
        CLOCK[0] += 1000
        with pytest.raises(HTTPException) as aged:
            await ask(hook_on, {"k": "1"}, lim1)
        assert aged.value.status_code == 400
