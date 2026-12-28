"""A listing read from the nodes the extension names (``named_nodes``), and the root gate it reads them under.

Rows: the default names nothing and changes nothing, the wiring of the root branch, the cursor (refusals and the restart),
a named page with the request's filters, order and connection limit, a node's extra fields, and the root gate extracted
from ``get_nodes``.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import edition_services
from app.connectors.sources.localKB.api import knowledge_hub_router
from app.connectors.sources.localKB.api.knowledge_hub_models import (
    KnowledgeHubNodesResponse,
    NodeItem,
    NodeType,
    OriginType,
    PaginationInfo,
)
from app.connectors.sources.localKB.api.knowledge_hub_router import (
    REFILL_SCAN_ROWS,
    _handle_get_nodes,
)
from app.connectors.sources.localKB.handlers.kh_bounded import (
    bound_key,
    decode_bounded_cursor,
    encode_bounded_cursor,
)
from app.connectors.sources.localKB.handlers.kh_listing_ext import (
    NO_LISTING,
    NO_NAMED,
    KnowledgeHubListing,
    NamedSet,
    RootGate,
    listing_unavailable,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.modules.retrieval.selection_scope import NamedNode

DIFFERENT_LISTING = "Invalid cursor: issued for a different listing"
PARENT = "11111111-1111-4111-8111-111111111111"
BASE_ARGS: dict[str, Any] = {
    "parent_id": None, "parent_type": None, "only_containers": False, "page": 1, "limit": 50,
    "sort_by": "name", "sort_order": "asc", "q": None, "node_types": None, "record_types": None,
    "origins": None, "connector_ids": None, "indexing_status": None, "created_at": None,
    "updated_at": None, "size": None, "flattened": None, "include": None, "cursor": None,
}


def _node(i: int, *, key: str = "records", name: str | None = None, connector: str = "c1", **doc: Any) -> NamedNode:  # noqa: ANN401
    return NamedNode(
        key=key, id=f"n{i:03d}",
        doc={"recordName": name or f"name {i:03d}", "connectorId": connector, "connectorName": "X", "mimeType": "text/plain",
             "createdAtTimestamp": 1000 + i, "updatedAtTimestamp": 2000 + i, **doc},
    )


def _item_of(node: NamedNode) -> NodeItem:
    return NodeItem(
        id=node.id, name=node.name, nodeType=NodeType(node.node_type), origin=OriginType.CONNECTOR,
        connectorId=node.doc.get("connectorId"), createdAt=node.created_at or 0, updatedAt=node.updated_at or 0, hasChildren=False,
    )


class Service:
    """The service as the router meets it: what a named page reads, and a plain page for the refill."""

    def __init__(self, refill_rows: int = 3) -> None:
        self.calls: list[dict[str, Any]] = []
        self.gate_calls = 0
        self.refill_rows = refill_rows
        self.cursor_ext = AsyncMock(return_value=None)
        self.config_service = MagicMock(get_config=AsyncMock(return_value={}))
        self.people: list[list[str]] = []
        self.fields_applied: list[tuple[list[str], set[str]]] = []

    async def named_gate(self, user_id: str, org_id: str, **kw: Any) -> RootGate:  # noqa: ANN401
        self.gate_calls += 1
        return RootGate("uk", {"gated_app_ids": ["app"], "grantee_ids": ["uk"]}, frozenset(), kw.get("within_app_ids"), None, None)

    async def named_node_items(self, user_id: str, org_id: str, nodes: Any) -> list[NodeItem]:  # noqa: ANN401
        return [_item_of(n) for n in nodes if n.node_type != "app"]

    async def apply_named_fields(self, items: list[NodeItem], fields: Any, user_id: str, org_id: str) -> None:  # noqa: ANN401
        self.fields_applied.append((list(fields), {i.id for i in items}))
        for item in items:
            for key, value in (fields.get(item.id) or {}).items():
                setattr(item, key, value)

    async def attach_people_for_user(self, items: list[NodeItem], user_id: str, org_id: str) -> None:
        self.people.append([i.id for i in items])

    async def _applied_filters(self, cursor: Any, user_id: str, org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        from app.connectors.sources.localKB.api.knowledge_hub_models import (
            AppliedFilters,
        )

        return AppliedFilters(sortBy=kw["sort_by"], sortOrder=kw["sort_order"])

    async def renewed_cursor(self, cursor: str, user_id: str, org_id: str) -> str:
        return cursor

    async def get_nodes(self, **kw: Any) -> KnowledgeHubNodesResponse:  # noqa: ANN401
        self.calls.append(kw)
        rows = [_item_of(_node(i + 900)) for i in range(self.refill_rows)]
        return KnowledgeHubNodesResponse(
            success=True, items=rows, pagination=PaginationInfo(limit=kw["limit"], totalItems=len(rows), hasNext=False, hasPrev=False),
        )


class Listing(KnowledgeHubListing):
    """An active listing that names ``nodes`` (or nothing: ``NO_NAMED``) and admits the refill's rows by ``rule``."""

    active = True

    def __init__(self, named: NamedSet = NO_NAMED, rule: Any = lambda item: True, *, order: list[str] | None = None) -> None:  # noqa: ANN401
        self.named, self.rule = named, rule
        self.events = order if order is not None else []
        self.named_calls: list[tuple[object, Any]] = []
        self.read_gate = False

    def canonical(self, params: Any) -> str | None:  # noqa: ANN401
        return params.get("k") if hasattr(params, "get") else None

    async def prepare(self, ext: str) -> object:
        self.events.append("prepare")
        return {"ext": ext}

    @contextlib.contextmanager
    def boundary(self):  # noqa: ANN201
        yield

    @contextlib.asynccontextmanager
    async def scope(self, prepared: object):  # noqa: ANN201
        yield

    def deadline_seconds(self) -> float | None:
        return 50.0

    async def admits(self, items: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(i.id for i in items if self.rule(i))

    def unavailable(self) -> HTTPException:
        return listing_unavailable()

    async def named_nodes(self, prepared: object, gate: Any) -> NamedSet:  # noqa: ANN401
        self.events.append("named")
        self.named_calls.append((prepared, gate))
        if self.read_gate:
            await gate()
        return self.named


def _request(query_params: dict[str, str] | None = None) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "user-1", "orgId": "org-1", "role": "member"}
    request.app.state.graph_provider = MagicMock()
    request.query_params = query_params or {"k": "1"}
    return request


def _with_listing(listing: Any) -> Any:  # noqa: ANN401
    return patch.object(edition_services, "knowledge_hub_listing", AsyncMock(return_value=listing))


async def _call(service: Any, request: MagicMock | None = None, **over: Any) -> Any:  # noqa: ANN401
    return await _handle_get_nodes(request=request or _request(), knowledge_hub_service=service, **{**BASE_ARGS, **over})


def _token(payload: dict[str, Any]) -> str:
    return "lim1." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def _named_cursor(**over: object) -> str:
    base: dict[str, Any] = {"m": "named", "n": 2, "f": {"listing_ext": "1"}, "b": bound_key(None), "t": int(time.time()), "o": [None, None]}
    return _token({**base, **over})


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(knowledge_hub_router, "ids_outside_connection", AsyncMock(return_value=set()))
    monkeypatch.setattr(knowledge_hub_router, "refuse_outside_connection", AsyncMock())


def _limited(monkeypatch: pytest.MonkeyPatch, outside: set[str] = frozenset()) -> None:  # type: ignore[assignment]
    monkeypatch.setattr(knowledge_hub_router, "connection_limit", lambda user: {"apps": ["a"]})
    monkeypatch.setattr(knowledge_hub_router, "connection_apps", AsyncMock(return_value=(frozenset({"a"}), frozenset())))
    monkeypatch.setattr(knowledge_hub_router, "ids_outside_connection", AsyncMock(side_effect=lambda r, g, o, u, ids: set(ids) & set(outside)))


NODES = [_node(i) for i in range(1, 8)]


# ---------------------------------------------------------------- the default names nothing

class TestTheDefault:
    async def test_no_listing_names_nothing(self) -> None:
        assert await NO_LISTING.named_nodes(None, AsyncMock()) == NamedSet(None, False)
        assert NO_NAMED == NamedSet(None, False)

    async def test_a_listing_that_subclasses_the_base_inherits_the_default(self) -> None:
        class Mine(KnowledgeHubListing):
            active = True

        gate = AsyncMock()
        assert await Mine().named_nodes(None, gate) == NamedSet(None, False)
        gate.assert_not_awaited()

    async def test_a_plain_request_reads_no_gate_and_asks_nothing_of_the_hook(self, monkeypatch: pytest.MonkeyPatch) -> None:
        service = Service()
        service.named_gate = AsyncMock(side_effect=AssertionError("the gate was read"))      # type: ignore[method-assign]
        service.get_nodes = AsyncMock(return_value=KnowledgeHubNodesResponse(success=True, items=[]))      # type: ignore[method-assign]
        with _with_listing(NO_LISTING):
            await _call(service, request=_request({}))
            await _call(service, request=_request({}), parent_id=PARENT)
        service.named_gate.assert_not_awaited()

    async def test_a_named_cursor_without_a_hook_is_the_400_it_always_was(self) -> None:
        service = Service()
        with _with_listing(NO_LISTING), pytest.raises(HTTPException) as refused:
            await _call(service, request=_request({}), cursor=_named_cursor())
        assert refused.value.status_code == 400 and refused.value.detail == DIFFERENT_LISTING
        assert service.calls == [] and service.gate_calls == 0

    async def test_below_a_parent_without_a_hook_the_cursor_reaches_the_service_untouched(self) -> None:
        service, token = Service(), _named_cursor()
        with _with_listing(NO_LISTING):
            await _call(service, request=_request({}), cursor=token, parent_id=PARENT)
        assert service.calls[0]["cursor"] == token and service.gate_calls == 0

    def test_the_named_mode_decodes(self) -> None:
        token = encode_bounded_cursor("named", 3, params={"listing_ext": "1"}, bound=bound_key(None), parent=(None, None))
        cursor = decode_bounded_cursor(token)
        assert (cursor.mode, cursor.seen, cursor.parent) == ("named", 3, (None, None))

    def test_a_mode_outside_the_three_is_still_unreadable(self) -> None:
        with pytest.raises(ValueError, match="unreadable"):
            decode_bounded_cursor(_token({"m": "other", "n": 0}))


class TestWhenTheListingIsAsked:
    async def test_the_root_without_search_text_asks(self) -> None:
        listing = Listing(NamedSet([NODES[0]]))
        with _with_listing(listing):
            await _call(Service())
        assert listing.events == ["prepare", "named"]
        assert listing.named_calls[0][0] == {"ext": "1"}            # what prepare built

    @pytest.mark.parametrize("over", [{"parent_id": PARENT}, {"q": "ab"}])
    async def test_a_parent_or_a_search_text_is_never_asked(self, over: dict) -> None:
        listing = Listing(NamedSet([NODES[0]]))
        with _with_listing(listing):
            await _call(Service(), **over)
        assert "named" not in listing.events

    async def test_a_refill_cursors_page_is_never_asked(self) -> None:
        listing = Listing(NamedSet([NODES[0]]))
        refill = _token({"m": "search", "n": 0, "c": "c200", "p": 2, "s": 0, "f": {"listing_ext": "1"}, "b": bound_key(None),
                         "t": int(time.time()), "o": [None, None]})
        with _with_listing(listing):
            await _call(Service(refill_rows=0), cursor=refill)
        assert "named" not in listing.events

    async def test_a_refused_cursor_is_refused_before_prepare_and_before_the_hook_is_asked(self) -> None:
        listing = Listing(NamedSet([NODES[0]]))
        with _with_listing(listing), pytest.raises(HTTPException) as refused:
            await _call(Service(), page=2)
        assert refused.value.status_code == 400 and listing.events == []

    async def test_the_gate_is_read_only_when_the_listing_asks_for_it(self) -> None:
        service, listing = Service(), Listing(NamedSet([NODES[0]]))
        with _with_listing(listing):
            await _call(service)
        assert service.gate_calls == 0
        listing.read_gate = True
        with _with_listing(listing):
            await _call(service)
        assert service.gate_calls == 1

    async def test_the_gate_is_read_at_most_once_however_often_it_is_asked(self) -> None:
        service = Service()

        class Twice(Listing):
            async def named_nodes(self, prepared: object, gate: Any) -> NamedSet:  # noqa: ANN401
                await gate()
                await gate()
                return self.named

        with _with_listing(Twice(NamedSet([NODES[0]]))):
            await _call(service)
        assert service.gate_calls == 1

    @pytest.mark.parametrize("over", [{"parent_id": PARENT}, {"q": "ab"}])
    async def test_a_request_that_is_not_a_candidate_reads_no_gate_even_from_a_greedy_listing(self, over: dict) -> None:
        service, listing = Service(), Listing(NamedSet([NODES[0]]))
        listing.read_gate = True
        with _with_listing(listing):
            await _call(service, **over)
        assert service.gate_calls == 0

    async def test_the_gate_carries_the_connection_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _limited(monkeypatch)
        seen: list[Any] = []
        service = Service()

        async def gate(user_id: str, org_id: str, **kw: Any) -> RootGate:  # noqa: ANN401
            seen.append(kw)
            return RootGate("uk", {}, frozenset(), kw["within_app_ids"], None, None)

        service.named_gate = gate       # type: ignore[method-assign]
        listing = Listing(NamedSet([NODES[0]]))
        listing.read_gate = True
        with _with_listing(listing):
            await _call(service, connector_ids="a")
        assert seen == [{"within_app_ids": frozenset({"a"}), "connector_ids": ["a"]}]


# ---------------------------------------------------------------- a named page

class TestANamedPage:
    async def test_the_page_is_the_named_nodes_in_the_providers_order_with_exact_totals(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(list(reversed(NODES))))):
            result = await _call(service, limit=3)
        assert [i.id for i in result.items] == ["n001", "n002", "n003"]
        assert result.pagination.totalItems == 7 and result.pagination.hasNext is True and not result.pagination.totalCapped
        assert service.calls == []                                   # nothing was scanned
        assert service.people == [["n001", "n002", "n003"]]

    async def test_the_next_cursor_is_a_named_cursor_that_resumes_the_same_listing(self) -> None:
        service = Service()
        listing = Listing(NamedSet(NODES))
        with _with_listing(listing):
            first = await _call(service, limit=3)
            cursor = decode_bounded_cursor(first.pagination.nextCursor)
            assert (cursor.mode, cursor.seen, cursor.parent) == ("named", 3, (None, None))
            second = await _call(service, limit=3, cursor=first.pagination.nextCursor)
            last = await _call(service, limit=3, cursor=second.pagination.nextCursor)
        assert [i.id for i in second.items] == ["n004", "n005", "n006"]
        assert [i.id for i in last.items] == ["n007"] and last.pagination.hasNext is False and last.pagination.nextCursor is None
        assert second.pagination.prevCursor is not None

    async def test_a_forged_offset_only_skips(self) -> None:
        with _with_listing(Listing(NamedSet(NODES))):
            result = await _call(Service(), limit=3, cursor=_named_cursor(n=5))
            beyond = await _call(Service(), limit=3, cursor=_named_cursor(n=500))
        assert [i.id for i in result.items] == ["n006", "n007"] and beyond.items == []

    @pytest.mark.parametrize(("over", "expect"), [
        ({"sort_by": "name", "sort_order": "desc"}, ["n007", "n006", "n005"]),
        ({"sort_by": "createdAt", "sort_order": "desc"}, ["n007", "n006", "n005"]),
        ({"node_types": "record"}, ["n001", "n002", "n003"]),
        ({"node_types": "folder"}, []),
        ({"connector_ids": "other"}, []),
        ({"created_at": "gte:1003,lte:1005"}, ["n003", "n004", "n005"]),
    ])
    async def test_the_requests_filters_and_order_apply(self, over: dict, expect: list[str]) -> None:
        with _with_listing(Listing(NamedSet(NODES))):
            result = await _call(Service(), limit=3, **over)
        assert [i.id for i in result.items] == expect

    async def test_what_the_connection_limit_does_not_admit_is_dropped_before_the_page_and_the_total(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _limited(monkeypatch, outside={"n002", "n004"})
        with _with_listing(Listing(NamedSet(NODES))):
            result = await _call(Service(), limit=3)
        assert [i.id for i in result.items] == ["n001", "n003", "n005"] and result.pagination.totalItems == 5

    async def test_counts_cover_the_whole_answer(self) -> None:
        with _with_listing(Listing(NamedSet(NODES))):
            result = await _call(Service(), limit=2, include="counts")
        assert result.counts is not None and result.counts.total == 7

    async def test_filter_options_and_permissions_come_from_one_row_read(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(NODES))):
            await _call(service, limit=2, include="availableFilters,permissions,counts,exactTotal")
        assert len(service.calls) == 1 and service.calls[0]["limit"] == 1
        assert service.calls[0]["include"] == ["availableFilters", "permissions"] and service.calls[0]["cursor"] is None

    async def test_an_empty_named_set_is_an_empty_page_not_a_refill(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet([]))):
            result = await _call(service)
        assert result.items == [] and result.pagination.hasNext is False and service.calls == []

    async def test_apps_are_never_rows(self) -> None:
        app = NamedNode(key="apps", id="app1", doc={"name": "A", "type": "X"})
        with _with_listing(Listing(NamedSet([app, NODES[0]]))):
            result = await _call(Service())
        assert [i.id for i in result.items] == ["n001"]


# ---------------------------------------------------------------- the nodes cannot be named: the refill

class TestWhenTheNodesAreNotNamed:
    async def test_the_refill_answers_and_says_nothing_of_it(self) -> None:
        service = Service()
        with _with_listing(Listing(NO_NAMED)):
            result = await _call(service)
        assert len(result.items) == 3 and not hasattr(result, "listingRestarted")
        assert "listingRestarted" not in result.model_dump(exclude_none=True)

    @pytest.mark.parametrize("no_422", [False, True])
    async def test_a_listing_too_wide_to_scan_answers_422_unless_told_not_to(self, no_422: bool) -> None:
        class Wide(Service):
            async def get_nodes(self, **kw: Any) -> KnowledgeHubNodesResponse:  # noqa: ANN401
                self.calls.append(kw)
                rows = [_item_of(_node(i + len(self.calls) * 1000)) for i in range(kw["limit"])]
                return KnowledgeHubNodesResponse(
                    success=True, items=rows, pagination=PaginationInfo(
                        limit=kw["limit"], totalItems=0, hasNext=True, hasPrev=False, nextCursor=f"c{len(self.calls)}"),
                )

        service = Wide()
        listing = Listing(NamedSet(None, no_422), rule=lambda item: False)
        if no_422:
            with _with_listing(listing):
                result = await _call(service)
            assert result.items == [] and result.pagination.hasNext is True and result.pagination.totalCapped is True
            assert result.pagination.nextCursor is not None
        else:
            with _with_listing(listing), pytest.raises(HTTPException) as refused:
                await _call(service)
            assert refused.value.status_code == 422
        assert sum(c["limit"] for c in service.calls) >= REFILL_SCAN_ROWS

    async def test_a_named_cursor_whose_set_is_gone_restarts_at_the_first_page(self) -> None:
        service = Service()
        with _with_listing(Listing(NO_NAMED)):
            result = await _call(service, cursor=_named_cursor(n=40), page=1)
        assert result.success and len(result.items) == 3
        assert result.listingRestarted is True
        assert result.model_dump()["listingRestarted"] is True
        assert service.calls[0]["cursor"] is None and service.calls[0]["page"] == 1
        assert result.pagination.page == 1

    async def test_the_restart_never_answers_422_even_when_the_refill_finds_nothing(self) -> None:
        class Wide(Service):
            async def get_nodes(self, **kw: Any) -> KnowledgeHubNodesResponse:  # noqa: ANN401
                return KnowledgeHubNodesResponse(
                    success=True, items=[], pagination=PaginationInfo(
                        limit=kw["limit"], totalItems=0, hasNext=True, hasPrev=False, nextCursor="c1"),
                )

        with _with_listing(Listing(NO_NAMED)):
            result = await _call(Wide(), cursor=_named_cursor())
        assert result.listingRestarted is True and result.items == []
        assert decode_bounded_cursor(result.pagination.nextCursor).mode == "search"

    async def test_a_named_cursor_is_not_answered_for_an_inactive_listing(self) -> None:
        listing = Listing(NamedSet(NODES))
        listing.active = False
        with _with_listing(listing), pytest.raises(HTTPException) as refused:
            await _call(Service(), cursor=_named_cursor())
        assert refused.value.status_code == 400

    @pytest.mark.parametrize("edit", [
        {"t": int(time.time()) - 10_000}, {"t": None}, {"b": "0" * 16}, {"n": -1}, {"n": "1"}, {"f": {"listing_ext": 1}},
        {"f": {"listing_ext": "1", "q": "ab"}}, {"o": [PARENT, "recordGroup"]},
    ])
    async def test_a_tampered_or_aged_named_cursor_is_a_400(self, edit: dict) -> None:
        payload = {"m": "named", "n": 2, "f": {"listing_ext": "1"}, "b": bound_key(None), "t": int(time.time()), "o": [None, None], **edit}
        if payload["t"] is None:
            del payload["t"]
        service = Service()
        with _with_listing(Listing(NamedSet(NODES))), pytest.raises(HTTPException) as refused:
            await _call(service, cursor=_token(payload))
        assert refused.value.status_code == 400 and service.calls == []

    async def test_a_named_cursor_below_a_parent_is_a_400(self) -> None:
        with _with_listing(Listing(NamedSet(NODES))), pytest.raises(HTTPException) as refused:
            await _call(Service(), cursor=_named_cursor(o=[PARENT, "recordGroup"]), parent_id=PARENT)
        assert refused.value.status_code == 400


# ---------------------------------------------------------------- golden: no new key

class TestNoRestartKeyUnlessRestarted:
    def test_the_field_is_not_declared_on_the_shared_model(self) -> None:
        assert "listingRestarted" not in KnowledgeHubNodesResponse.model_fields

    async def test_bodies_without_a_restart_carry_no_key(self) -> None:
        with _with_listing(Listing(NamedSet(NODES))):
            named = await _call(Service(), limit=2)
        with _with_listing(Listing(NO_NAMED)):
            refill = await _call(Service())
        with _with_listing(NO_LISTING):
            plain = await _call(_plain_service(), request=_request({}))
        for body in (named, refill, plain):
            assert "listingRestarted" not in json.dumps(body.model_dump(), default=str)


def _plain_service() -> Service:
    return Service()


# ---------------------------------------------------------------- a node's extra fields

def _real_service() -> KnowledgeHubService:
    graph = AsyncMock()
    graph.get_user_by_user_id.return_value = {"_key": "uk1", "email": "u@example.com"}
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "test-secret"}
    log = logging.getLogger("kh_named_test")
    log.setLevel(logging.CRITICAL)
    return KnowledgeHubService(logger=log, graph_provider=graph, config_service=config)


class TestExtra:
    async def test_extra_fields_are_set_on_the_row_after_it_is_built(self) -> None:
        service = _real_service()
        plain, extra = _node(1), NamedNode(key="records", id="n002", doc=_node(2).doc, extra={"flag": {"a": 1}, "count": 3})
        items = await service.named_node_items("u", "o", [plain, extra])
        assert [i.id for i in items] == ["n001", "n002"]
        dumped = [i.model_dump() for i in items]
        assert "flag" not in dumped[0] and dumped[1]["flag"] == {"a": 1} and dumped[1]["count"] == 3

    async def test_a_node_with_no_extra_is_the_row_it_always_was(self) -> None:
        service = _real_service()
        node = _node(1)
        assert node.extra == {}
        before = (await service.named_node_items("u", "o", [node]))[0].model_dump()
        again = (await service.named_node_items("u", "o", [NamedNode(key=node.key, id=node.id, doc=node.doc)]))[0].model_dump()
        assert before == again and set(before) == set(NodeItem.model_fields)

    @pytest.mark.parametrize("key", ["name", "id", "webUrl", "nodeType", "hasChildren"])
    async def test_an_extra_key_that_a_row_already_has_is_refused(self, key: str) -> None:
        service = _real_service()
        node = NamedNode(key="records", id="n001", doc=_node(1).doc, extra={key: "x"})
        with pytest.raises(ValueError, match="already has"):
            await service.named_node_items("u", "o", [node])

    @pytest.mark.parametrize(("container", "want"), [(False, False), (True, True)])
    async def test_a_node_is_listed_with_the_rows_own_arrow_rule_until_the_extension_settles_it(self, container: bool, want: bool) -> None:
        service = _real_service()
        node = NamedNode(key="recordGroups" if container else "records", id="n001", doc=_node(1).doc)
        assert (await service.named_node_items("u", "o", [node]))[0].hasChildren is want

    async def test_apps_take_no_extra(self) -> None:
        service = _real_service()
        app = NamedNode(key="apps", id="a1", doc={"name": "A"}, extra={"x": 1})
        assert await service.named_node_items("u", "o", [app]) == []


# ---------------------------------------------------------------- the root gate

GRANTS = {"grantee_ids": ["uk"], "gated_app_ids": ["a1", "a2", "a3", "a4"]}
FRESH = {"grantee_ids": ["uk"], "gated_app_ids": ["a1", "a2", "a3", "a4", "a5"], "by_connector": {"a1": ["r1"], "a2": ["r2"], "a5": ["r5"]}}


def _provider(*, per_connector: bool, pages_read: bool, hidden: frozenset[str] = frozenset({"a3"}), log: list[str] | None = None) -> AsyncMock:
    log = log if log is not None else []
    graph = AsyncMock()
    graph.get_user_by_user_id.return_value = {"_key": "uk"}
    graph.kh_grants_per_connector = per_connector

    async def v2(**kw: Any) -> dict:  # noqa: ANN401
        log.append("v2")
        return {k: list(v) for k, v in GRANTS.items()}

    async def v3(**kw: Any) -> dict:  # noqa: ANN401
        log.append("v3")
        return {k: (dict(v) if isinstance(v, dict) else list(v)) for k, v in FRESH.items()}

    async def hide(ids: Any) -> list[str]:  # noqa: ANN401
        log.append(f"hidden:{','.join(sorted(ids))}")
        return [i for i in ids if i in hidden or i == "a5" and "a5" in hidden]

    async def ready(user_key: str, org_id: str, gated: Any) -> bool:  # noqa: ANN401
        log.append("ready")
        return pages_read

    graph.get_knowledge_hub_access_context_v2.side_effect = v2
    graph.get_knowledge_hub_access_v3.side_effect = v3
    graph.get_hidden_app_ids.side_effect = hide
    graph.kh_pages_read_grants.side_effect = ready
    graph.log = log
    return graph


def _gate_service(graph: AsyncMock) -> KnowledgeHubService:
    service = _real_service()
    service.graph_provider = graph
    service._excluded_apps = AsyncMock(return_value=frozenset({"a2"}))         # type: ignore[method-assign]
    return service


async def _reference_gate(graph: AsyncMock, service: KnowledgeHubService, *, within_app_ids: Any, connector_ids: Any, flatten: bool) -> dict:  # noqa: ANN401
    """The gate as ``get_nodes`` and ``_v2_nodes`` computed it inline before ``root_gate`` and ``flatten_gate`` existed."""
    from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
        _only_apps,
        _without_apps,
    )

    user_key, org_id = "uk", "o"
    excluded = await service._excluded_apps("u", org_id)
    access = _without_apps(await graph.get_knowledge_hub_access_context_v2(user_key=user_key, org_id=org_id), excluded)
    within = None
    filters: dict[str, Any] = {"connector_ids": connector_ids}
    if within_app_ids is not None:
        within = frozenset(within_app_ids)
        if connector_ids:
            within &= frozenset(connector_ids)
        filters["connector_ids"] = sorted(within)
        access = _only_apps(access, within)
    hidden = frozenset(await graph.get_hidden_app_ids(access["gated_app_ids"]))
    access = _without_apps(access, hidden)
    excluded = excluded | hidden
    first = access
    if flatten and (graph.kh_grants_per_connector is not True or not await graph.kh_pages_read_grants(user_key, org_id, sorted(access["gated_app_ids"]))):
        fresh = await graph.get_knowledge_hub_access_v3(user_key=user_key, org_id=org_id)
        gained = sorted(set(fresh.get("gated_app_ids") or ()) - set(access.get("gated_app_ids") or ()) - excluded)
        hidden_now = frozenset(await graph.get_hidden_app_ids(gained)) if gained else frozenset()
        access = _without_apps(fresh, excluded | hidden_now)
        if within is not None:
            access = _only_apps(access, within)
    return {"first": first, "access": access, "excluded": excluded, "within": within, "filters": filters["connector_ids"]}


SHAPES = [
    pytest.param(True, True, id="per-connector, grants current (Neo4j, PG)"),
    pytest.param(False, True, id="grants read once for all (ArangoDB)"),
    pytest.param(True, False, id="per-connector, grants copy stale (PG)"),
]
LIMITS = [pytest.param(None, None, id="no limit"), pytest.param(["a1", "a4"], None, id="limit"), pytest.param(["a1", "a4"], ["a4", "a9"], id="limit and connector filter")]


class TestArrowsOfThePage:
    """A listing that settles the arrows of its rows is asked for the rows of the page it returns, after the filters, the order and the offset, and never for the others."""

    async def test_the_arrows_are_asked_for_the_page_rows_only_and_set_on_them(self) -> None:
        asked: list[list[str]] = []

        async def arrows(ids: list[str]) -> dict[str, bool]:
            asked.append(list(ids))
            return {ids[0]: True}

        with _with_listing(Listing(NamedSet(NODES, False, arrows))):
            result = await _call(Service(), limit=3, sort_by="name", sort_order="desc")
        assert asked == [["n007", "n006", "n005"]]
        assert [i.hasChildren for i in result.items] == [True, False, False]          # one answered, the others keep the row's own rule

    async def test_a_filter_and_the_offset_come_before_the_arrows(self) -> None:
        asked: list[list[str]] = []

        async def arrows(ids: list[str]) -> dict[str, bool]:
            asked.append(list(ids))
            return {}

        # The filter is the cursor's (a cursor's own parameters decide the request), and a row it drops stands BEFORE the offset:
        # filtering after the slice would hand the arrows a different pair.
        group = NamedNode(key="recordGroups", id="g000", doc={"groupName": "name 000", "connectorId": "c1"})
        nodes = [group, *NODES]
        with _with_listing(Listing(NamedSet(nodes, False, arrows))):
            await _call(Service(), limit=2, cursor=_named_cursor(n=2, f={"listing_ext": "1", "node_types": "record"}))
        assert asked == [["n003", "n004"]]

    async def test_an_empty_page_asks_nothing(self) -> None:
        async def arrows(ids: list[str]) -> dict[str, bool]:
            raise AssertionError("asked")

        with _with_listing(Listing(NamedSet(NODES, False, arrows))):
            result = await _call(Service(), limit=3, cursor=_named_cursor(n=500))
        assert result.items == []

    async def test_an_answer_that_ran_out_of_time_reads_the_request_from_the_providers_pages_with_no_422(self) -> None:
        from app.connectors.sources.localKB.handlers.kh_listing_ext import NamedFallback

        async def arrows(ids: list[str]) -> dict[str, bool]:
            raise NamedFallback

        service, listing = Service(), Listing(NamedSet(NODES, False, arrows))
        with _with_listing(listing):
            result = await _call(service)
        assert service.calls and result.items and all(i.id not in {n.id for n in NODES} for i in result.items)       # the provider's own rows, not the named ones


class TestAGateAlreadyRead:
    """A root gate settled for the viewer is read once: a listing that has to start again over the provider's own pages is given it, and a gate read fresh is not read fresh again."""

    async def test_a_gate_read_fresh_is_returned_as_it_is(self) -> None:
        graph = _provider(per_connector=False, pages_read=False)
        service = _gate_service(graph)
        gate = await service.named_gate("u", "o", within_app_ids=None, connector_ids=None)
        assert gate is not None and gate.v3
        before = list(graph.log)
        assert await service.flatten_gate(gate, org_id="o") is gate
        assert graph.log == before

    @pytest.mark.parametrize(("fresh", "reads"), [(False, ["v3"]), (True, [])])
    async def test_a_root_search_of_a_gate_read_fresh_does_not_read_the_grants_or_the_hidden_apps_again(self, fresh: bool, reads: list[str]) -> None:
        graph = _provider(per_connector=False, pages_read=False)
        service = _gate_service(graph)
        gate = await service.named_gate("u", "o", within_app_ids=None, connector_ids=None)
        assert gate is not None and gate.v3
        log: list[str] = []
        graph2 = _provider(per_connector=False, pages_read=False, log=log)
        service.graph_provider = graph2
        stop = RuntimeError("stop after the gate")
        service._walk_pages = AsyncMock(side_effect=stop)                               # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="stop after the gate"):
            await service._v2_nodes(
                user_id="u", user_key="uk", org_id="o", parent_id=None, parent_type=None, limit=10, page=1, cursor=None, sort_by="name", sort_order="asc",
                filters={}, flatten=True, want_counts=False, access=gate.access, excluded=gate.excluded, within=gate.within, fresh=fresh,
            )
        assert [r for r in log if r == "v3" or r.startswith("hidden")] == reads

    async def test_get_nodes_hands_a_gate_read_fresh_to_its_search_as_fresh(self) -> None:
        graph = _provider(per_connector=False, pages_read=False)
        service = _gate_service(graph)
        gate = await service.named_gate("u", "o", within_app_ids=None, connector_ids=None)
        seen: list[dict] = []

        async def stop(**kw: Any) -> None:  # noqa: ANN401
            seen.append(kw)
            raise RuntimeError("stop")

        service._v2_nodes = stop                                                         # type: ignore[method-assign]
        for held, _want in ((gate, True), (None, None)):
            service._resolve_user = AsyncMock(return_value={"_key": "uk"})               # type: ignore[method-assign]
            with contextlib.suppress(Exception):
                await service.get_nodes(user_id="u", org_id="o", flattened=True, gate=held)
        assert seen and seen[0].get("fresh") is True and all("fresh" not in kw for kw in seen[1:])

    async def test_the_pages_of_a_listing_that_starts_again_are_read_from_the_gate_it_already_has(self) -> None:
        service, listing = Service(), Listing(NamedSet(None, True))
        listing.read_gate = True
        with _with_listing(listing):
            await _call(service)
        assert service.gate_calls == 1 and service.calls
        assert all(call.get("gate") is not None and call["gate"].user_key == "uk" for call in service.calls)

    async def test_a_listing_that_read_no_gate_passes_none(self) -> None:
        service, listing = Service(), Listing(NamedSet(None, True))
        with _with_listing(listing):
            await _call(service)
        assert service.gate_calls == 0 and all("gate" not in call for call in service.calls)


class TestRootGate:
    @pytest.mark.parametrize(("per_connector", "pages_read"), SHAPES)
    @pytest.mark.parametrize(("within", "connectors"), LIMITS)
    async def test_the_gate_and_the_reads_that_make_it_are_what_get_nodes_made_inline(
        self, per_connector: bool, pages_read: bool, within: Any, connectors: Any,  # noqa: ANN401
    ) -> None:
        mine, theirs = _provider(per_connector=per_connector, pages_read=pages_read), _provider(per_connector=per_connector, pages_read=pages_read)
        service = _gate_service(mine)
        gate = await service.named_gate("u", "o", within_app_ids=within, connector_ids=connectors)
        want = await _reference_gate(theirs, _gate_service(theirs), within_app_ids=within, connector_ids=connectors, flatten=True)
        assert gate is not None
        assert (gate.access, gate.excluded, gate.within) == (want["access"], want["excluded"], want["within"])
        assert gate.narrowed == (want["filters"] if within is not None else None)
        assert mine.log == theirs.log                      # the same reads, in the same order

    @pytest.mark.parametrize(("per_connector", "pages_read"), SHAPES)
    async def test_the_fresh_read_is_taken_exactly_where_the_provider_cannot_read_its_grants_in_the_page(
        self, per_connector: bool, pages_read: bool,
    ) -> None:
        graph = _provider(per_connector=per_connector, pages_read=pages_read)
        gate = await _gate_service(graph).named_gate("u", "o", within_app_ids=None, connector_ids=None)
        assert gate is not None and gate.v3 is (not (per_connector and pages_read))
        assert ("by_connector" in gate.access) is gate.v3

    async def test_a_hidden_or_excluded_app_is_never_in_the_gate(self) -> None:
        graph = _provider(per_connector=False, pages_read=True, hidden=frozenset({"a3", "a5"}))
        gate = await _gate_service(graph).named_gate("u", "o", within_app_ids=None, connector_ids=None)
        assert gate is not None
        assert set(gate.access["gated_app_ids"]) == {"a1", "a4"} and set(gate.access["by_connector"]) == {"a1"}
        assert {"a2", "a3", "a5"} <= gate.excluded | {"a5"}

    async def test_an_unknown_viewer_has_no_gate(self) -> None:
        graph = _provider(per_connector=True, pages_read=True)
        service = _gate_service(graph)
        service._resolve_user = AsyncMock(return_value=None)         # type: ignore[method-assign]
        assert await service.named_gate("u", "o", within_app_ids=None, connector_ids=None) is None
        graph.get_knowledge_hub_access_context_v2.assert_not_awaited()

    async def test_below_a_parent_the_gate_is_not_narrowed_or_hidden(self) -> None:
        graph = _provider(per_connector=True, pages_read=True)
        service = _gate_service(graph)
        gate = await service.root_gate(user_key="uk", org_id="o", excluded=frozenset(), parent_id=PARENT, within_app_ids=["a1"], connector_ids=None)
        assert gate.access["gated_app_ids"] == GRANTS["gated_app_ids"] and gate.within is None and gate.narrowed is None
        graph.get_hidden_app_ids.assert_not_awaited()

    @pytest.mark.parametrize(("per_connector", "pages_read"), SHAPES)
    async def test_get_nodes_keeps_its_order_its_filter_side_effect_and_the_filter_options_gate(
        self, per_connector: bool, pages_read: bool, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``availableFilters`` reads the gate before the search refreshes it; the search reads the refreshed one; the
        ``connector_ids`` filter carries the limit; and the reads happen in the order they always did."""
        graph = _provider(per_connector=per_connector, pages_read=pages_read)
        service = _gate_service(graph)
        seen: dict[str, Any] = {}

        def filters_of(user_key: str, org_id: str, access: dict) -> Any:  # noqa: ANN401
            seen["filter_options"] = (graph.log.copy(), access)         # recorded when it is asked, not when its task runs

            async def nothing() -> None:
                return None

            return nothing()

        async def search(graph_provider: Any, **kw: Any) -> Any:  # noqa: ANN401
            seen["search"] = (graph.log.copy(), kw["access"], kw["filters"]["connector_ids"], kw["limit_apps"])
            raise _Stop

        class _Stop(Exception):
            pass

        service._get_available_filters = filters_of          # type: ignore[method-assign]
        service._get_cursor_secret = AsyncMock(return_value=b"s" * 32)     # type: ignore[method-assign]
        monkeypatch.setattr("app.connectors.sources.localKB.handlers.knowledge_hub_service.search_page", search)
        await service.get_nodes("u", "o", include=["availableFilters"], flattened=True, within_app_ids=["a1", "a4"], connector_ids=None)
        reads_before_options, options_gate = seen["filter_options"]
        reads_before_search, search_gate, narrowed, limit_apps = seen["search"]
        assert reads_before_options == ["v2", "hidden:a1,a4"]          # the options read the gate as the first read left it
        assert "by_connector" not in options_gate and options_gate["gated_app_ids"] == ["a1", "a4"]
        assert narrowed == ["a1", "a4"] and limit_apps == ["a1", "a4"]
        assert reads_before_search[:2] == ["v2", "hidden:a1,a4"]
        assert ("by_connector" in search_gate) is (not (per_connector and pages_read))


class TestFieldsOfThePage:
    """A listing that supplies the fields of its rows beyond their documents is asked for the rows of the page it returns only, after the filters, the order and the offset, and what it
    answers is set on those rows; a listing that cannot answer in time is read from the providers' pages."""

    async def test_the_fields_are_asked_for_the_page_rows_only_and_set_on_them(self) -> None:
        asked: list[list[str]] = []

        async def fields(ids: list[str]) -> dict[str, dict[str, Any]]:
            asked.append(list(ids))
            return {ids[0]: {"connector": "CONNECTOR"}}

        service = Service()
        with _with_listing(Listing(NamedSet(NODES, False, None, fields))):
            result = await _call(service, limit=3, sort_by="name", sort_order="desc")
        assert asked == [["n007", "n006", "n005"]] and service.fields_applied[0][1] == {"n007", "n006", "n005"}
        assert [i.connector for i in result.items] == ["CONNECTOR", None, None]

    async def test_a_listing_with_no_fields_asks_nothing(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(NODES, False))):
            await _call(service, limit=3)
        assert service.fields_applied == []

    async def test_an_answer_that_ran_out_of_time_reads_the_request_from_the_providers_pages(self) -> None:
        from app.connectors.sources.localKB.handlers.kh_listing_ext import NamedFallback

        async def fields(ids: list[str]) -> dict[str, dict[str, Any]]:
            raise NamedFallback

        service, listing = Service(), Listing(NamedSet(NODES, False, None, fields))
        with _with_listing(listing):
            result = await _call(service, limit=3)
        assert service.calls and result is not None


class TestRecordTypesOfAFolder:
    """The ``record_types`` filter narrows to the rows that are records where the listing's store says so (a folder is none); a listing that says otherwise keeps a folder whose record type matches."""

    @staticmethod
    def _rows(hold_folders: bool) -> list[str]:
        from app.connectors.sources.localKB.api import knowledge_hub_router as R

        def make(node_id: str, node_type: str) -> NodeItem:
            return NodeItem(id=node_id, name=node_id, nodeType=NodeType(node_type), origin=OriginType.CONNECTOR, recordType="FILE", createdAt=0, updatedAt=0, hasChildren=False)

        folder, record = make("f", "folder"), make("r", "record")
        query = {"q": None, "node_types": None, "record_types": ["FILE"], "origins": None, "indexing_status": None, "connector_ids": None, "only_containers": False,
                 "created_at": None, "updated_at": None, "size": None, "author_ids": None}
        return [i.id for i in (folder, record) if R._admits(i, query, record_types_hold_folders=hold_folders)]

    def test_a_folder_is_no_record_where_the_store_filters_on_the_node_type(self) -> None:
        assert self._rows(False) == ["r"]

    def test_the_default_and_a_store_that_holds_folders_keep_the_folder(self) -> None:
        assert self._rows(True) == ["f", "r"]


# ---------------------------------------------------------------- what a review of the named page asked for

class TestAnEmptySearchText:
    async def test_a_cursor_issued_for_q_empty_is_accepted_on_the_next_page(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(NODES))):
            first = await _call(service, limit=3, q="")
            assert [i.id for i in first.items] == ["n001", "n002", "n003"]
            carried = decode_bounded_cursor(first.pagination.nextCursor).params
            second = await _call(service, limit=3, q="", cursor=first.pagination.nextCursor)
        assert "q" not in carried and [i.id for i in second.items] == ["n004", "n005", "n006"]

    async def test_a_cursor_that_carries_the_empty_text_is_accepted_and_one_that_carries_text_is_not(self) -> None:
        with _with_listing(Listing(NamedSet(NODES))):
            ok = await _call(Service(), limit=3, cursor=_named_cursor(f={"listing_ext": "1", "q": ""}))
            with pytest.raises(HTTPException) as refused:
                await _call(Service(), limit=3, cursor=_named_cursor(f={"listing_ext": "1", "q": "ab"}))
        assert [i.id for i in ok.items] == ["n003", "n004", "n005"] and refused.value.status_code == 400


class TestResumedByKey:
    async def test_a_row_that_stops_matching_between_pages_hides_no_other_row(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(NODES[:3]))):
            first = await _call(service, limit=1)
        assert [i.id for i in first.items] == ["n001"]
        with _with_listing(Listing(NamedSet(NODES[1:3]))):             # n001 is gone
            second = await _call(service, limit=1, cursor=first.pagination.nextCursor)
        assert [i.id for i in second.items] == ["n002"] and second.pagination.totalItems == 2 and second.pagination.hasNext

    async def test_a_row_that_appears_before_the_key_is_not_repeated(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(NODES[1:4]))):
            first = await _call(service, limit=2)
        assert [i.id for i in first.items] == ["n002", "n003"]
        with _with_listing(Listing(NamedSet(NODES[0:4]))):             # n001 appeared above the key
            second = await _call(service, limit=2, cursor=first.pagination.nextCursor)
        assert [i.id for i in second.items] == ["n004"] and second.pagination.totalItems == 4 and second.pagination.hasPrev

    async def test_the_key_row_itself_gone_resumes_after_its_place(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(NODES))):
            first = await _call(service, limit=2, sort_by="createdAt", sort_order="desc")
        assert [i.id for i in first.items] == ["n007", "n006"]
        with _with_listing(Listing(NamedSet([n for n in NODES if n.id != "n006"]))):
            second = await _call(service, limit=2, sort_by="createdAt", sort_order="desc", cursor=first.pagination.nextCursor)
        assert [i.id for i in second.items] == ["n005", "n004"]

    async def test_the_previous_cursor_leads_back_by_key(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(NODES))):
            first = await _call(service, limit=2)
            second = await _call(service, limit=2, cursor=first.pagination.nextCursor)
            third = await _call(service, limit=2, cursor=second.pagination.nextCursor)
            back = await _call(service, limit=2, cursor=third.pagination.prevCursor)
            start = await _call(service, limit=2, cursor=second.pagination.prevCursor)
        assert [i.id for i in third.items] == ["n005", "n006"] and [i.id for i in back.items] == ["n003", "n004"]
        assert [i.id for i in start.items] == ["n001", "n002"] and not start.pagination.hasPrev

    async def test_a_cursor_with_no_key_is_still_read_by_its_offset(self) -> None:
        with _with_listing(Listing(NamedSet(NODES))):
            result = await _call(Service(), limit=3, cursor=_named_cursor(n=2))
        assert [i.id for i in result.items] == ["n003", "n004", "n005"]

    async def test_a_key_of_the_wrong_kind_is_the_constant_400(self) -> None:
        with _with_listing(Listing(NamedSet(NODES))), pytest.raises(HTTPException) as refused:
            await _call(Service(), limit=3, sort_by="createdAt", cursor=_named_cursor(k=["text", "n001"]))
        assert refused.value.status_code == 400


class TestFieldsThatDecide:
    @staticmethod
    def _sizes() -> Any:  # noqa: ANN401
        async def fields(ids: list[str]) -> dict[str, dict[str, Any]]:
            return {"n003": {"sizeInBytes": 4096}, "n005": {"sizeInBytes": 10}}
        return fields

    async def test_a_size_filter_reads_the_size_the_fields_supply_before_it_cuts(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(NODES, False, None, self._sizes()))):
            result = await _call(service, limit=5, size="gte:1024")
        assert [i.id for i in result.items] == ["n003"] and result.pagination.totalItems == 1

    async def test_a_size_sort_orders_by_the_size_the_fields_supply(self) -> None:
        with _with_listing(Listing(NamedSet(NODES, False, None, self._sizes()))):
            result = await _call(Service(), limit=3, sort_by="size", sort_order="desc")
        assert [i.id for i in result.items] == ["n003", "n005", "n001"]          # the rows with no size last

    async def test_fields_that_decide_nothing_are_read_for_the_page_only(self) -> None:
        service = Service()
        with _with_listing(Listing(NamedSet(NODES, False, None, self._sizes()))):
            await _call(service, limit=2)
        assert {i for _, ids in service.fields_applied for i in ids} == {"n001", "n002"}


class TestMetaOfANamedPage:
    async def test_the_options_are_read_without_the_author_filter_so_a_too_wide_author_read_cannot_replace_the_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(knowledge_hub_router, "_authored", AsyncMock(return_value=frozenset(n.id for n in NODES)))

        class Wide(Service):
            async def get_nodes(self, **kw: Any) -> KnowledgeHubNodesResponse:  # noqa: ANN401
                self.calls.append(kw)
                if kw.get("author_ids"):
                    return KnowledgeHubNodesResponse(success=False, error="too wide", errorCode=422, items=[])
                return await super().get_nodes(**kw)

        service = Service.__new__(Wide)
        Service.__init__(service)
        with _with_listing(Listing(NamedSet(NODES))):
            result = await _call(service, limit=3, author_ids="user-1", include="availableFilters,permissions")
        assert result.success and [i.id for i in result.items] == ["n001", "n002", "n003"]
        assert service.calls[0]["author_ids"] is None
        assert result.filters.applied is not None


class TestPeopleFacetsOnANamedPage:
    """A named page reads both people facets through ``_authored`` alone (the stores' matcher is the only filter there): each facet sent is a clause a record must meet.
    The matcher is faked with the stores' rule: one clause is an edge of its type to one of its people, and the clauses are ANDed."""

    AUTHORED = {"n001": ["ann"], "n002": ["ann"], "n003": ["bob"]}
    MODIFIED = {"n001": ["bob"], "n002": ["ann"], "n003": ["ann"]}

    def _graph(self) -> MagicMock:
        from app.services.graph_db.common.utils import kh_author_edges

        async def matching(record_ids: list[str], org_id: str, *, people: list[dict], **_: object) -> frozenset[str]:
            assert org_id == "org-1"
            found = set(record_ids)
            for clause in people:
                wanted = set(clause["userIds"]) | set(clause["personIds"])
                by_record = self.AUTHORED if clause["outTypes"] == kh_author_edges() else self.MODIFIED
                found = {i for i in found if set(by_record.get(i, ())) & wanted}
            return frozenset(found)

        graph = MagicMock()
        graph.get_record_ids_matching = AsyncMock(side_effect=matching)
        return graph

    async def _ids(self, **people: str) -> list[str]:
        request = _request()
        request.app.state.graph_provider = self._graph()
        with _with_listing(Listing(NamedSet(NODES))):
            result = await _call(Service(), request=request, **people)
        return [i.id for i in result.items]

    async def test_author_alone(self) -> None:
        assert await self._ids(author_ids="ann") == ["n001", "n002"]

    async def test_modifier_alone_lists_what_the_person_edited(self) -> None:
        assert await self._ids(modifier_ids="ann") == ["n002", "n003"]

    async def test_both_facets_keep_only_the_records_that_meet_both(self) -> None:
        assert await self._ids(author_ids="ann", modifier_ids="ann") == ["n002"]
        assert await self._ids(author_ids="ann", modifier_ids="bob") == ["n001"]

    async def test_a_person_with_no_edge_is_the_same_answer_as_no_match(self) -> None:
        assert await self._ids(modifier_ids="nobody") == [] == await self._ids(modifier_ids="person-of-another-org")


class TestAListingFromBeforeTheHooks:
    async def test_one_with_neither_named_nodes_nor_app_ids_is_read_as_it_always_was(self) -> None:
        class Old:
            """The listing protocol as it was: no ``named_nodes``, no ``app_ids``, and not a subclass of the protocol."""

            active = True

            def canonical(self, params: Any) -> str | None:  # noqa: ANN401
                return "1"

            async def prepare(self, ext: str) -> object:
                return {}

            def boundary(self) -> Any:  # noqa: ANN401
                return contextlib.nullcontext()

            @contextlib.asynccontextmanager
            async def scope(self, prepared: object) -> Any:  # noqa: ANN401
                yield

            def deadline_seconds(self) -> float:
                return 50.0

            async def admits(self, items: Any) -> frozenset[str]:  # noqa: ANN401
                return frozenset(i.id for i in items)

            def unavailable(self) -> HTTPException:
                return listing_unavailable()

        assert not hasattr(Old, "named_nodes") and not hasattr(Old, "app_ids")
        for node_types in (None, "app,record"):
            with _with_listing(Old()):
                result = await _call(Service(), node_types=node_types)
            assert len(result.items) == 3


class TestOneGateForConcurrentAsks:
    async def test_two_asks_at_once_read_the_gate_once(self) -> None:
        import asyncio

        class Slow(Service):
            async def named_gate(self, user_id: str, org_id: str, **kw: Any) -> RootGate:  # noqa: ANN401
                await asyncio.sleep(0)          # a read that is still under way when the second ask arrives
                return await super().named_gate(user_id, org_id, **kw)

        service = Slow()

        class Together(Listing):
            async def named_nodes(self, prepared: object, gate: Any) -> NamedSet:  # noqa: ANN401
                first, second = await asyncio.gather(gate(), gate())
                assert first == second and first is not second    # one read; each hook gets its own copy
                return self.named

        with _with_listing(Together(NamedSet([NODES[0]]))):
            await _call(service)
        assert service.gate_calls == 1


class TestTheMetaReadFailing:
    @pytest.mark.parametrize("code", [422, 503])
    async def test_the_page_stands_when_the_one_row_read_for_the_options_fails(self, code: int) -> None:
        class Failing(Service):
            async def get_nodes(self, **kw: Any) -> KnowledgeHubNodesResponse:  # noqa: ANN401
                self.calls.append(kw)
                return KnowledgeHubNodesResponse(success=False, error="refused", errorCode=code, items=[])

        service = Failing()
        with _with_listing(Listing(NamedSet(NODES))):
            result = await _call(service, limit=3, include="availableFilters,permissions")
        assert result.success and [i.id for i in result.items] == ["n001", "n002", "n003"]
        assert result.permissions is None and result.filters.applied is not None and result.filters.available is None
        assert len(service.calls) == 1


class TestAnEmptyTextWithNoListing:
    async def test_the_plain_listing_under_a_connection_limit_keeps_the_text_it_was_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _limited(monkeypatch)
        seen: list[dict[str, Any]] = []

        async def inside(request: Any, service: Any, query: Any, *, bounded: Any, params: dict[str, Any]) -> Any:  # noqa: ANN401
            seen.append(params)
            return KnowledgeHubNodesResponse(success=True, items=[])

        monkeypatch.setattr(knowledge_hub_router, "_root_inside_connection", inside)
        with _with_listing(NO_LISTING):
            await _call(Service(), request=_request({}), q="")
        assert seen and seen[0]["q"] == ""
