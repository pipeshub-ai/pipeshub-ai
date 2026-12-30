"""A person's own access to the hidden file collections of projects ends with their account, whoever removed it."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.routes import entity
from app.services.principal_lifecycle import project_access
from app.services.principal_lifecycle.project_access import (
    end_project_file_access,
    give_back_project_file_access,
)
from app.services.principal_lifecycle.user_handover import (
    give_back_handover,
    handover_key,
    record_handover,
)
from app.services.principal_lifecycle.user_transfer import transfer_user_ownership
from tests.unit.services.principal_lifecycle.support import FakeGraph, FakeKv

ORG = "org-1"


class Graph(FakeGraph):
    """A transaction that is rolled back leaves the edges as they were when it opened."""

    async def begin_transaction(self, *a: Any, **k: Any) -> str:  # noqa: ANN401
        txn = await super().begin_transaction(*a, **k)
        self.opened = {key: dict(props) for key, props in self.edges.items()}
        return txn

    async def rollback_transaction(self, transaction: str) -> None:
        self.edges = self.opened

    async def update_edge(self, from_key: str, to_key: str, updates: dict, collection: str, transaction: str | None = None) -> bool:
        edge = self.edges.get((collection, *from_key.split("/"), *to_key.split("/")))
        if edge is not None:
            edge.update(updates)
        return edge is not None

    async def create_edges_if_absent(self, edges: list[dict], collection: str, transaction: str | None = None, **_: Any) -> None:  # noqa: ANN401
        await self.batch_create_edges(
            [e for e in edges if self.edge(collection, e["from_collection"], e["from_id"], e["to_collection"], e["to_id"]) is None], collection,
        )

    async def edge_neighbors(self, collection: str, keys: list[str], *, match: Any, **_: Any) -> dict[str, list[str]]:  # noqa: ANN401
        if match.direction == "in":
            return await super().edge_neighbors(collection, keys, match=match)
        out: dict[str, list[str]] = {}
        for (ec, fc, fk, tc, tk) in self.edges:
            if (ec, fc, tc) == (match.collection, collection, match.other_collection) and fk in keys:
                out.setdefault(fk, []).append(f"{tc}/{tk}")
        return out

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], fields: list[str], **_: Any) -> list[dict]:  # noqa: ANN401
        assert field == "id"
        docs = self.docs.get(collection, {})
        return [{"id": v, **{f: docs[v].get(f) for f in fields if f != "id"}} for v in values if v in docs]

    async def get_user_by_user_id(self, user_id: str, *, org_id: str | None = None, **_: Any) -> dict | None:  # noqa: ANN401
        users = self.docs.get("users", {}).values()
        return next((dict(d) for d in users if d.get("userId") == user_id and d.get("orgId") == org_id), None)


def _world() -> Graph:
    """The person holds a grant on every kind of collection, and is already switched off: lists of people leave them out."""
    g = Graph()
    g.put("users", "uk", userId="u1", orgId=ORG, isActive=False)
    g.put("users", "ok", userId="owner", orgId=ORG, isActive=True)
    g.put("users", "fk", userId="f1", orgId="org-2", isActive=True)
    project = {"orgId": ORG, "type": "KB", "isHidden": True, "createdBy": "owner"}
    g.put("apps", "open", **project)
    g.put("apps", "private", **project)
    g.put("apps", "opened-first", **{**project, "createdBy": "u1"})
    g.put("apps", "owned", **{**project, "createdBy": "u1"})
    g.put("apps", "shared", **{**project, "isHidden": False})
    g.put("apps", "drive", orgId=ORG, type="GOOGLE_DRIVE", createdBy="owner")
    g.put("apps", "foreign", **{**project, "orgId": "org-2"})
    for app, role in (
        ("open", "READER"), ("private", "WRITER"), ("opened-first", "OWNER"), ("owned", "OWNER"),
        ("shared", "READER"), ("drive", "READER"), ("foreign", "READER"),
    ):
        g.link("permission", "users", "uk", "apps", app, role=role)
    g.link("userAppRelation", "users", "uk", "apps", "opened-first")
    g.link("userAppRelation", "users", "uk", "apps", "drive")
    for app in ("open", "private", "opened-first"):
        g.link("permission", "users", "ok", "apps", app, role="OWNER")
    g.link("permission", "users", "uk", "teams", "t1", role="READER")
    g.link("permission", "teams", "t1", "apps", "open", role="READER")
    g.link("permission", "teams", "all_org-1", "apps", "open", role="READER")
    return g


@pytest.fixture(autouse=True)
def told(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    mocks = {name: AsyncMock() for name in ("notify_kb_records_changed", "notify_principals_changed")}
    for name, mock in mocks.items():
        monkeypatch.setattr(project_access, name, mock)
    return mocks


async def test_only_the_persons_own_access_to_projects_that_are_not_theirs_goes(told: dict[str, AsyncMock]) -> None:
    g = _world()
    before = dict(g.edges)

    assert len(await end_project_file_access(g, FakeKv({}), ORG, "u1", keep=["owned"], restore=False)) == 3

    gone = {(coll, to) for (coll, _, _, _, to) in before.keys() - g.edges.keys()}
    assert gone == {
        ("permission", "open"), ("permission", "private"), ("permission", "opened-first"), ("userAppRelation", "opened-first"),
    }
    assert all(k[2] == "uk" for k in before.keys() - g.edges.keys())
    assert {c.args for c in told["notify_kb_records_changed"].await_args_list} == {(kb, ORG) for kb in ("open", "private", "opened-first")}
    told["notify_principals_changed"].assert_awaited_once_with(ORG, user_ids=["u1"])


@pytest.mark.parametrize(("only", "gone"), [
    ([], set()),
    (["open"], {"open"}),
    # Not a project's, another organization's, unknown, or one to keep: named or not, it stays.
    (["open", "shared", "drive", "foreign", "nowhere", "owned"], {"open"}),
])
async def test_with_only_nothing_else_goes_and_an_empty_one_is_nothing(only: list[str], gone: set[str]) -> None:
    g = _world()
    before = dict(g.edges)
    taken = await end_project_file_access(g, FakeKv({}), ORG, "u1", keep=["owned"], restore=False, only=only)
    assert {t["id"] for t in taken} == gone
    assert {to for (*_, to) in before.keys() - g.edges.keys()} == gone

    other = dict(g.edges)
    assert await end_project_file_access(g, FakeKv({}), "org-2", "u1", keep=[], restore=False, only=["private"]) == []
    assert g.edges == other


async def test_a_second_run_finds_nothing_and_still_tells_the_caches(told: dict[str, AsyncMock]) -> None:
    g = _world()
    await end_project_file_access(g, FakeKv({}), ORG, "u1", keep=[], restore=False)
    left = dict(g.edges)
    assert len(await end_project_file_access(g, FakeKv({}), ORG, "u1", keep=[], restore=False)) == 0
    assert g.edges == left
    assert told["notify_principals_changed"].await_count == 2


@pytest.mark.parametrize(("org", "user"), [("org-2", "u1"), (ORG, "f1"), (ORG, "nobody")])
async def test_a_person_of_another_organization_is_as_unknown_as_no_one(org: str, user: str) -> None:
    g = _world()
    before = dict(g.edges)
    assert len(await end_project_file_access(g, FakeKv({}), org, user, keep=[], restore=False)) == 0
    assert g.edges == before


async def test_a_run_that_fails_half_way_takes_nothing(told: dict[str, AsyncMock]) -> None:
    g = _world()
    before = dict(g.edges)
    delete = g.batch_delete_edges

    async def fails_on_memberships(edges: list[dict], collection: str, *a: Any, **k: Any) -> int:  # noqa: ANN401
        if collection == "userAppRelation":
            raise ConnectionError("graph down")
        return await delete(edges, collection, *a, **k)

    with patch.object(g, "batch_delete_edges", fails_on_memberships), pytest.raises(ConnectionError):
        await end_project_file_access(g, FakeKv({}), ORG, "u1", keep=["owned"], restore=False)
    assert g.edges == before
    told["notify_kb_records_changed"].assert_not_awaited()

    assert len(await end_project_file_access(g, FakeKv({}), ORG, "u1", keep=["owned"], restore=False)) == 3


async def test_a_restore_leaves_what_was_given_since_the_account_was_read() -> None:
    """Two restores at once: the other one is through, and the person was just added to a project again."""
    g = _world()
    for kb, at in (("open", 99), ("private", 100), ("opened-first", 101)):
        g.edge("permission", "users", "uk", "apps", kb)["createdAtTimestamp"] = at
    g.edge("userAppRelation", "users", "uk", "apps", "opened-first")["createdAtTimestamp"] = 99

    taken = await end_project_file_access(g, FakeKv({}), ORG, "u1", keep=["owned"], restore=True, given_before=100)

    assert taken == [{"id": "open", "role": "READER", "listed": False}, {"id": "opened-first", "role": None, "listed": True}]
    assert g.edge("permission", "users", "uk", "apps", "open") is None
    assert g.edge("permission", "users", "uk", "apps", "private")["role"] == "WRITER"
    assert g.edge("permission", "users", "uk", "apps", "opened-first")["role"] == "OWNER"


async def test_a_grant_renewed_while_a_restore_runs_stays() -> None:
    g = _world()
    g.in_transaction = lambda: g.link("permission", "users", "uk", "apps", "open", role="WRITER", createdAtTimestamp=200)
    await end_project_file_access(g, FakeKv({}), ORG, "u1", keep=["owned"], restore=True, given_before=100)
    assert g.edge("permission", "users", "uk", "apps", "open")["role"] == "WRITER"
    assert g.edge("permission", "users", "uk", "apps", "private") is None


async def test_what_was_taken_comes_back_when_the_account_stays(told: dict[str, AsyncMock]) -> None:
    g = _world()
    before = {k: v.get("role") for k, v in g.edges.items()}
    taken = await end_project_file_access(g, FakeKv({}), ORG, "u1", keep=["owned"], restore=False)
    told["notify_principals_changed"].reset_mock()

    # Somebody else's organization, or its collections: nothing.
    assert await give_back_project_file_access(g, "org-2", "u1", taken) == 0
    others = [{"id": kb, "role": "OWNER", "listed": True} for kb in ("foreign", "shared", "drive", "nowhere")]
    held = dict(g.edges)
    assert await give_back_project_file_access(g, ORG, "u1", others) == 0
    assert g.edges == held

    # Given anew since: that role stays.
    g.link("permission", "users", "uk", "apps", "open", role="WRITER")
    assert await give_back_project_file_access(g, ORG, "u1", taken) == 3
    now = {k: v.get("role") for k, v in g.edges.items()}
    assert now == {**before, ("permission", "users", "uk", "apps", "open"): "WRITER"}
    told["notify_principals_changed"].assert_awaited_once_with(ORG, user_ids=["u1"])


@pytest.mark.parametrize("removed_again", [False, True])
async def test_a_restore_does_not_give_back_a_project_collection_they_only_created(removed_again: bool) -> None:
    """The hand-over goes by the creator, so an earlier removal recorded it with what was really theirs."""
    g = _world()
    g.put("users", "hk", userId="heir", orgId=ORG, isActive=True)
    for kb in ("opened-first", "owned", "shared"):
        g.docs["apps"][kb].update(createdBy="heir", name=kb, updatedAtTimestamp=5)
        g.edges.pop(("permission", "users", "uk", "apps", kb), None)
        g.link("permission", "users", "hk", "apps", kb, role="OWNER")
    key = handover_key(ORG, "u1")
    kv = FakeKv({key: {"heirUserId": "heir", "heirKey": "hk", "items": [
        {"c": "apps", "id": kb, "at": 5, "name": kb, "set": {"createdBy": "u1"}} for kb in ("opened-first", "owned", "shared")
    ]}})

    if removed_again:
        # The heir owns the projects by now, so nothing is named as the person's: what was recorded stays recorded.
        await end_project_file_access(g, kv, ORG, "u1", keep=[], restore=False)
    await end_project_file_access(g, kv, ORG, "u1", keep=["owned"], restore=True)
    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 2

    assert g.edge("permission", "users", "uk", "apps", "opened-first") is None
    assert g.edge("userAppRelation", "users", "uk", "apps", "opened-first") is None
    for kb in ("owned", "shared"):
        assert g.edge("permission", "users", "uk", "apps", kb)["role"] == "OWNER"


async def _hand_over(g: Graph, kv: FakeKv) -> None:
    async def record(items: list[dict]) -> None:
        await record_handover(g, kv, ORG, "u1", heir_user_id="heir", heir_key="hk", items=items)

    await transfer_user_ownership(g, ORG, user_key="uk", user_id="u1", heir_user_id="heir", record=record)


def _with_heir() -> Graph:
    g = _world()
    g.put("users", "hk", userId="heir", orgId=ORG, isActive=True)
    g.docs["apps"]["shared"]["createdBy"] = "u1"
    for kb in ("opened-first", "owned", "shared"):
        g.docs["apps"][kb].update(name=kb, updatedAtTimestamp=5)
    return g


async def test_a_removal_recorded_after_the_restore_was_asked_for_gives_back_no_more() -> None:
    """The removal's event is handled later than the restore's request: nothing is recorded yet when it is asked."""
    g, kv = _with_heir(), FakeKv({})
    await end_project_file_access(g, kv, ORG, "u1", keep=["owned"], restore=False)
    await end_project_file_access(g, kv, ORG, "u1", keep=["owned"], restore=True)
    await _hand_over(g, kv)

    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 2

    assert g.docs["apps"]["opened-first"]["createdBy"] == "heir"
    assert g.edge("permission", "users", "uk", "apps", "opened-first") is None
    assert g.edge("userAppRelation", "users", "uk", "apps", "opened-first") is None
    for kb in ("owned", "shared"):
        assert g.edge("permission", "users", "uk", "apps", kb)["role"] == "OWNER"


async def test_the_last_restore_decides_also_for_a_removal_recorded_after_an_earlier_one_was_given_back() -> None:
    """Removed and restored twice, with the events of both handled after the second request."""
    g, kv = _with_heir(), FakeKv({})
    await end_project_file_access(g, kv, ORG, "u1", keep=["owned", "opened-first"], restore=True)
    await end_project_file_access(g, kv, ORG, "u1", keep=["owned"], restore=True)
    for given in (2, 2):
        await _hand_over(g, kv)
        assert await give_back_handover(g, kv, ORG, "u1", "uk") == given
        assert g.edge("permission", "users", "uk", "apps", "opened-first") is None
        assert g.edge("permission", "users", "uk", "apps", "owned")["role"] == "OWNER"


async def test_a_restore_that_names_no_collections_gives_back_what_was_recorded() -> None:
    """Asked by a Node API from before the route."""
    g, kv = _with_heir(), FakeKv({})
    await _hand_over(g, kv)
    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 3
    assert kv.keys[handover_key(ORG, "u1")] == {}


async def test_a_record_that_is_deleted_while_items_are_given_back_is_not_written_again() -> None:
    g, kv = _with_heir(), FakeKv({})
    await end_project_file_access(g, kv, ORG, "u1", keep=["owned"], restore=True)
    await _hand_over(g, kv)
    update_node_fields_if_match = g.update_node_fields_if_match

    async def deleted_meanwhile(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        kv.keys.pop(handover_key(ORG, "u1"), None)
        return await update_node_fields_if_match(*a, **k)

    g.update_node_fields_if_match = deleted_meanwhile
    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 2
    assert handover_key(ORG, "u1") not in kv.keys


@pytest.mark.parametrize("named", [{"projectCollections": ["owned"]}, {}], ids=["collections-named", "collections-not-named"])
async def test_what_a_removal_records_while_items_are_given_back_comes_back_with_the_next_restore(named: dict) -> None:
    """Only that: an item given back is not given a second time, and what it held of the heir's role is not kept."""
    g, kv = _with_heir(), FakeKv({})
    key = handover_key(ORG, "u1")
    kv.keys[key] = {**named, "heirUserId": "heir", "heirKey": "hk", "items": [
        {"c": "apps", "id": "owned", "at": 5, "name": "owned", "set": {"createdBy": "u1"}, "heirRole": "READER"},
    ]}
    g.docs["apps"]["owned"]["createdBy"] = g.docs["apps"]["shared"]["createdBy"] = "heir"
    update_node_fields_if_match = g.update_node_fields_if_match

    async def removed_meanwhile(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        g.update_node_fields_if_match = update_node_fields_if_match
        await record_handover(g, kv, ORG, "u1", heir_user_id="heir", heir_key="hk", items=[
            {"c": "apps", "id": "shared", "at": 5, "name": "shared", "set": {"createdBy": "u1"}},
        ])
        return await update_node_fields_if_match(*a, **k)

    g.update_node_fields_if_match = removed_meanwhile
    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 1
    assert [i["id"] for i in kv.keys[key]["items"]] == ["shared"]
    assert g.docs["apps"]["shared"]["createdBy"] == "heir"

    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 1
    assert g.docs["apps"]["shared"]["createdBy"] == "u1"
    assert kv.keys[key] == named
    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 0


async def test_a_share_the_heir_lost_since_an_item_was_given_back_does_not_return() -> None:
    """The give-back stopped before its last write, so the record still names the role the heir had at the first removal."""
    g, kv = _with_heir(), FakeKv({})
    key = handover_key(ORG, "u1")
    g.link("permission", "users", "hk", "apps", "owned", role="READER")
    await _hand_over(g, kv)
    recorded = kv.keys[key]
    assert {i["id"]: i.get("heirRole") for i in recorded["items"]}["owned"] == "READER"
    await give_back_handover(g, kv, ORG, "u1", "uk")
    assert g.edge("permission", "users", "hk", "apps", "owned")["role"] == "READER"
    kv.keys[key] = recorded

    del g.edges["permission", "users", "hk", "apps", "owned"]
    await _hand_over(g, kv)
    assert {i["id"]: i.get("heirRole") for i in kv.keys[key]["items"]}["owned"] is None
    await give_back_handover(g, kv, ORG, "u1", "uk")
    assert g.docs["apps"]["owned"]["createdBy"] == "u1"
    assert g.edge("permission", "users", "hk", "apps", "owned") is None


class TestTheRoute:
    @staticmethod
    def _request(graph: Graph, org: str | None = ORG) -> MagicMock:
        request = MagicMock()
        request.state.user = {"orgId": org, "scopes": ["principal:erase"]}
        request.app.state.graph_provider = graph
        request.app.container.config_service.return_value = FakeKv({})
        return request

    async def test_the_org_is_the_tokens(self) -> None:
        g = _world()
        body = entity.ProjectAccessEndRequest(userId="u1", keep=["owned"], restore=False)
        other = await entity.end_project_access_route(self._request(g, "org-2"), body)
        assert (other.status_code, other.body) == (200, b'{"closed":0,"taken":[]}')
        assert g.edge("permission", "users", "uk", "apps", "open") is not None

        ended = json.loads((await entity.end_project_access_route(self._request(g), body)).body)
        assert ended["closed"] == 3
        assert g.edge("permission", "users", "uk", "apps", "open") is None

        back = entity.ProjectAccessGiveBackRequest(userId="u1", taken=ended["taken"])
        other = await entity.give_back_project_access_route(self._request(g, "org-2"), back)
        assert (other.status_code, other.body) == (200, b'{"given":0}')
        assert g.edge("permission", "users", "uk", "apps", "open") is None
        assert (await entity.give_back_project_access_route(self._request(g), back)).body == b'{"given":3}'
        assert g.edge("permission", "users", "uk", "apps", "open")["role"] == "READER"

    @pytest.mark.parametrize(("only", "closed"), [([], 0), (["private"], 1), (None, 3)])
    async def test_only_is_passed_on_also_when_it_is_empty(self, only: list[str] | None, closed: int) -> None:
        body = entity.ProjectAccessEndRequest(userId="u1", keep=["owned"], restore=False, only=only)
        assert json.loads((await entity.end_project_access_route(self._request(_world()), body)).body)["closed"] == closed

    @pytest.mark.parametrize("org", [None, ""])
    async def test_a_token_without_an_org_is_refused_and_nothing_is_taken(self, org: str | None) -> None:
        g = _world()
        g.put("users", "xk", userId="u1", orgId=org)
        before = dict(g.edges)
        with pytest.raises(HTTPException) as refused:
            await entity.end_project_access_route(
                self._request(g, org), entity.ProjectAccessEndRequest(userId="u1", keep=[], restore=False),
            )
        assert refused.value.status_code == 401
        assert g.edges == before

    async def test_a_failure_answers_503_and_logs_ids_only(self) -> None:
        request = self._request(_world())
        log = request.app.container.logger.return_value
        with patch.object(entity, "end_project_file_access", AsyncMock(side_effect=RuntimeError("name of a person"))):
            with pytest.raises(HTTPException) as refused:
                await entity.end_project_access_route(request, entity.ProjectAccessEndRequest(userId="u1", keep=[], restore=False))
        assert refused.value.status_code == 503
        assert log.error.call_args.args[1:] == (ORG, "u1", "RuntimeError")

    @pytest.mark.parametrize("body", [
        {"userId": "u1", "restore": False},
        {"userId": "u1", "keep": None, "restore": False},
        {"userId": "u1", "keep": []},
        {"keep": [], "restore": False},
        {"userId": "u1", "keep": [], "restore": False, "orgId": "org-2"},
        {"userId": "../u2", "keep": [], "restore": False},
        {"userId": "u1", "keep": [], "restore": True, "givenBefore": 0},
    ])
    def test_the_body_names_a_user_and_what_stays_and_no_org(self, body: dict) -> None:
        with pytest.raises(ValidationError):
            entity.ProjectAccessEndRequest.model_validate(body)
