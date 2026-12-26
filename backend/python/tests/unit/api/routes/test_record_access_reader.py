"""One access request per reader: the route Node calls for every read of a chat answers for every record
id the read needs (up to 10,000), resolving the reader and their grants once and checking the ids a
chunk at a time. It says which ids are deleted apart from the ones the reader may not open, and until
when its answer holds. A reader whose account was removed or switched off is refused, and a chunk that
cannot be checked fails the whole answer."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api.routes import chatbot
from app.api.routes.chatbot import (
    RecordAccessRequest,
    check_viewer_record_access,
    deleted_among,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.interface.graph_db_provider import AccessCheck

VIEWER = {"orgId": "org-1", "userId": "viewer"}


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    return request


class Graph:
    """A graph that knows who the reader is, what they may open and which records exist. ``elsewhere`` holds
    another organization's nodes by collection (a record's value is its ``isDeleted``). Like the Neo4j and
    ArangoDB stores, a lookup by id reads every organization's nodes unless ``scoped`` (as PostgreSQL reads
    only the bound organization's); ``get_org_apps`` always reads one organization's apps. Every record and
    group sits in its organization's connector ``conn-<org>``. ``orgless`` holds nodes stored with no usable
    orgId: (collection, id, owning org, the stored orgId value (None for absent, or ""), isDeleted)."""

    def __init__(self, user: dict[str, Any] | None, opens: set[str], records: dict[str, bool] | None = None,
                 groups: set[str] = frozenset(), apps: set[str] = frozenset(),
                 elsewhere: dict[str, dict[str, bool]] | None = None, *, scoped: bool = False,
                 inactive_apps: set[str] = frozenset(),
                 orgless: list[tuple[str, str, str, str | None, bool]] = (),
                 stray_apps: set[str] = frozenset()) -> None:
        self.user = user
        self.opens = opens
        self.records = records or {}
        self.groups, self.apps = set(groups), set(apps)
        self.elsewhere = elsewhere or {}
        self.scoped = scoped
        self.inactive_apps = set(inactive_apps)
        self.orgless = list(orgless)
        self.stray_apps = set(stray_apps)
        self.user_reads = 0
        self.grant_reads = 0
        self.chunks: list[int] = []
        self.in_flight = 0
        self.most = 0
        self.fail_on_chunk: int | None = None

    async def get_user_by_user_id(self, *_a: object, **_k: object) -> dict[str, Any] | None:
        self.user_reads += 1
        return self.user

    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str, **_k: object) -> dict[str, Any]:
        self.grant_reads += 1
        return {"grantee_ids": [user_key]}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: list[str], access: dict[str, Any] | None = None,
                           **_k: object) -> AccessCheck:
        assert access == {"grantee_ids": [user_key]}, "every chunk reuses the grants read once"
        self.in_flight += 1
        self.most = max(self.most, self.in_flight)
        self.chunks.append(len(node_ids))
        index = len(self.chunks)
        try:
            await asyncio.sleep(0.01)
            if self.fail_on_chunk is not None and index == self.fail_on_chunk:
                raise PermissionVerificationUnavailableError("statement timed out")
            ok = frozenset(i for i in node_ids if i in self.opens)
            return AccessCheck(node_ids=ok, names={i: f"name {i}" for i in ok})
        finally:
            self.in_flight -= 1

    def _mine(self, collection: str) -> dict[str, bool]:
        if collection == "records":
            return self.records
        pool = self.groups if collection == "recordGroups" else self.apps
        return dict.fromkeys(pool, False)

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], **_k: object) -> list[dict]:
        assert field == "id"
        rows = []
        for org, nodes in (("org-1", self._mine(collection)), ("org-2", self.elsewhere.get(collection, {}))):
            if self.scoped and org != "org-1":
                continue
            for v in values:
                if v in nodes:
                    row = {"id": v, "orgId": org, "connectorId": f"conn-{org}"}
                    if collection == "records":
                        row["isDeleted"] = nodes[v]
                    rows.append(row)
        for coll, v, owner, stored, is_deleted in self.orgless:
            if coll != collection or v not in values or (self.scoped and owner != "org-1"):
                continue
            row = {"id": v, **({} if owner == "no connector" else {"connectorId": f"conn-{owner}"}),
                   **({} if stored is None else {"orgId": stored})}
            if collection == "records":
                row["isDeleted"] = is_deleted
            rows.append(row)
        return rows

    async def get_org_apps(self, org_id: str, *, active_only: bool = True, app_ids: list[str] | None = None,
                           **_k: object) -> list[dict]:
        pool = (self.apps if org_id == "org-1" else set(self.elsewhere.get("apps", {}))) | {f"conn-{org_id}"}
        rows = [{"_key": a, "id": a, "orgId": org_id} for a in sorted(pool)]
        if org_id == "org-1":
            # Linked to the caller by an orgAppRelation edge, yet stamped with another organization's orgId.
            rows += [{"_key": a, "id": a, "orgId": "org-2"} for a in sorted(self.stray_apps)]
        return [r for r in rows
                if (app_ids is None or r["_key"] in app_ids) and not (active_only and r["_key"] in self.inactive_apps)]

    async def get_records_by_weburls(self, *_a: object, **_k: object) -> list[dict]:
        return []


LIVE = {"_key": "u-key", "userId": "viewer", "orgId": "org-1", "isActive": True}


@pytest.mark.asyncio
async def test_one_request_carries_up_to_ten_thousand_ids() -> None:
    assert len(RecordAccessRequest(recordIds=[f"r{i}" for i in range(10_000)]).recordIds) == 10_000
    with pytest.raises(ValueError):
        RecordAccessRequest(recordIds=[f"r{i}" for i in range(10_001)])


@pytest.mark.asyncio
async def test_the_reader_and_grants_are_read_once_and_the_ids_checked_four_chunks_at_a_time() -> None:
    ids = [f"r{i}" for i in range(4_100)]
    graph = Graph(LIVE, opens=set(ids[:10]))
    out = await check_viewer_record_access(_request({"recordIds": ids}), graph, VIEWER)
    assert graph.user_reads == 1
    assert graph.grant_reads == 1
    assert sorted(graph.chunks) == [100] + [500] * 8
    assert graph.most == 4
    assert out["accessible"] == ids[:10]


@pytest.mark.asyncio
async def test_a_chunk_that_cannot_be_checked_fails_the_whole_answer() -> None:
    graph = Graph(LIVE, opens={"r1"})
    graph.fail_on_chunk = 2
    with pytest.raises(HTTPException) as err:
        await check_viewer_record_access(_request({"recordIds": [f"r{i}" for i in range(1_200)]}), graph, VIEWER)
    assert err.value.status_code == 503


@pytest.mark.asyncio
async def test_deleted_ids_are_said_apart_from_the_ones_the_reader_may_not_open() -> None:
    graph = Graph(
        LIVE,
        opens={"open"},
        records={"open": False, "forbidden": False, "deleted": True},
        groups={"folder"},
    )
    out = await check_viewer_record_access(
        _request({"recordIds": ["open", "forbidden", "deleted", "gone", "folder"]}), graph, VIEWER
    )
    assert out["accessible"] == ["open"]
    # A record marked deleted, and an id that names nothing at all; never a forbidden record or a folder.
    assert out["deleted"] == ["deleted", "gone"]


@pytest.mark.asyncio
async def test_another_orgs_live_record_reads_as_an_id_that_names_nothing() -> None:
    """The deleted lookup is the reader's org's. Another org's live record, folder or app reads as gone, as an
    id that names nothing does, so the answer never tells whether an id of another org exists."""
    graph = Graph(
        LIVE,
        opens=set(),
        records={"mine": False},
        elsewhere={"records": {"theirs": False, "theirs-deleted": True}, "recordGroups": {"their-folder": False},
                   "apps": {"their-app": False}},
    )
    ids = ["mine", "theirs", "theirs-deleted", "their-folder", "their-app", "nowhere"]
    out = await check_viewer_record_access(_request({"recordIds": ids}), graph, VIEWER)
    assert out["accessible"] == []
    # Only the reader's own live record is one they may not open; everything else answers as "nowhere" does.
    assert out["deleted"] == ["theirs", "theirs-deleted", "their-folder", "their-app", "nowhere"]


@pytest.mark.asyncio
async def test_a_lookup_of_deleted_records_that_fails_excuses_none() -> None:
    graph = Graph(LIVE, opens=set())
    graph.get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
    out = await check_viewer_record_access(_request({"recordIds": ["x"]}), graph, VIEWER)
    assert out["deleted"] == []


@pytest.mark.asyncio
async def test_the_answer_says_until_when_it_holds() -> None:
    before = int(time.time() * 1000)
    out = await check_viewer_record_access(_request({"recordIds": ["r1"]}), Graph(LIVE, opens={"r1"}), VIEWER)
    assert before + 25_000 <= out["validUntil"] <= int(time.time() * 1000) + chatbot.RECORD_ACCESS_VALID_MS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user",
    [
        {**LIVE, "isActive": False},
        {**LIVE, "isDisabled": True},
    ],
    ids=["removed", "switched off"],
)
async def test_a_reader_whose_account_is_not_active_is_refused(user: dict[str, Any]) -> None:
    graph = Graph(user, opens={"r1"})
    with pytest.raises(HTTPException) as err:
        await check_viewer_record_access(_request({"recordIds": ["r1"]}), graph, VIEWER)
    assert err.value.status_code == 403
    assert graph.chunks == []


@pytest.mark.asyncio
async def test_an_account_written_before_those_fields_is_read_as_live() -> None:
    user = {"_key": "u-key", "userId": "viewer", "orgId": "org-1"}
    out = await check_viewer_record_access(_request({"recordIds": ["r1"]}), Graph(user, opens={"r1"}), VIEWER)
    assert out["accessible"] == ["r1"]


@pytest.mark.asyncio
async def test_a_grants_read_that_fails_is_a_503() -> None:
    graph = Graph(LIVE, opens={"r1"})
    graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
    with pytest.raises(HTTPException) as err:
        await check_viewer_record_access(_request({"recordIds": ["r1"]}), graph, VIEWER)
    assert err.value.status_code == 503


# Only the caller's organization's nodes are considered: an id that names another organization's record,
# record group or app is answered exactly as an id that names nothing (and as it would be were that node
# deleted), whatever the store.
_OTHER_WORLDS = {
    "other-org record": {"records": {"x": False}},
    "other-org deleted record": {"records": {"x": True}},
    "other-org record group": {"recordGroups": {"x": False}},
    "other-org app": {"apps": {"x": False}},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("elsewhere", list(_OTHER_WORLDS.values()), ids=list(_OTHER_WORLDS))
@pytest.mark.parametrize("scoped", [False, True], ids=["unscoped store", "scoped store"])
async def test_another_organizations_node_reads_as_no_node(elsewhere: dict[str, dict[str, bool]], scoped: bool) -> None:
    there = await check_viewer_record_access(
        _request({"recordIds": ["x"]}), Graph(LIVE, opens=set(), elsewhere=elsewhere, scoped=scoped), VIEWER,
    )
    nowhere = await check_viewer_record_access(_request({"recordIds": ["x"]}), Graph(LIVE, opens=set()), VIEWER)
    for out in (there, nowhere):
        out.pop("validUntil")
    assert there == nowhere
    assert there["deleted"] == ["x"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True], ids=["unscoped store", "scoped store"])
async def test_the_answer_is_the_same_with_every_other_organizations_node_removed(scoped: bool) -> None:
    mine = {"records": {"open": False, "forbidden": False, "deleted": True}, "groups": {"folder"}, "apps": {"kb"}}
    # Every id also names a node of the other organization, deleted or not, in every collection.
    ids = ["open", "forbidden", "deleted", "folder", "kb", "gone", "theirs", "theirs-deleted", "their-folder", "their-app"]
    elsewhere = {
        "records": {**dict.fromkeys(ids, False), "theirs-deleted": True, "deleted": False},
        "recordGroups": dict.fromkeys(ids, False),
        "apps": dict.fromkeys(ids, False),
    }

    async def ask(other: dict[str, dict[str, bool]]) -> dict[str, Any]:
        graph = Graph(LIVE, opens={"open"}, records=mine["records"], groups=mine["groups"], apps=mine["apps"],
                      elsewhere=other, scoped=scoped)
        out = await check_viewer_record_access(_request({"recordIds": ids}), graph, VIEWER)
        out.pop("validUntil")
        return out

    shared, alone = await ask(elsewhere), await ask({})
    assert shared == alone
    # The caller's own: a forbidden record, a folder and an app are not excused; a deleted record and the rest are.
    assert shared["deleted"] == ["deleted", "gone", "theirs", "theirs-deleted", "their-folder", "their-app"]


@pytest.mark.asyncio
async def test_a_same_org_record_is_said_apart_whether_deleted_or_not() -> None:
    graph = Graph(LIVE, opens=set(), records={"live": False, "deleted": True})
    out = await check_viewer_record_access(_request({"recordIds": ["live", "deleted"]}), graph, VIEWER)
    assert out["deleted"] == ["deleted"]


@pytest.mark.asyncio
async def test_a_same_org_app_that_is_switched_off_still_names_a_node() -> None:
    graph = Graph(LIVE, opens=set(), apps={"kb"}, inactive_apps={"kb"})
    out = await check_viewer_record_access(_request({"recordIds": ["kb"]}), graph, VIEWER)
    assert out["deleted"] == []


@pytest.mark.asyncio
async def test_an_app_lookup_that_fails_excuses_none() -> None:
    graph = Graph(LIVE, opens=set())
    graph.get_org_apps = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
    out = await check_viewer_record_access(_request({"recordIds": ["x"]}), graph, VIEWER)
    assert out["deleted"] == []


# A node stored without an orgId (a group a sync creates from a record carries none; its connector does) is the
# organization's whose connector it sits in: the caller's is said apart as any of its nodes is, another's is no node.
_ORGLESS = [
    ("records", "r-none", None, False), ("records", "r-empty", "", False), ("records", "r-gone", None, True),
    ("recordGroups", "g-none", None, False), ("recordGroups", "g-empty", "", False),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True], ids=["unscoped store", "scoped store"])
async def test_the_callers_node_without_an_org_id_is_its_own(scoped: bool) -> None:
    graph = Graph(LIVE, opens=set(), scoped=scoped, orgless=[(c, i, "org-1", o, d) for c, i, o, d in _ORGLESS])
    out = await check_viewer_record_access(_request({"recordIds": [i for _, i, _, _ in _ORGLESS]}), graph, VIEWER)
    # As on a store where every node carries its orgId: the live record and the groups are present, the deleted record deleted.
    assert out["deleted"] == ["r-gone"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True], ids=["unscoped store", "scoped store"])
async def test_another_organizations_node_without_an_org_id_reads_as_no_node(scoped: bool) -> None:
    ids = [i for _, i, _, _ in _ORGLESS]
    graph = Graph(LIVE, opens=set(), scoped=scoped, orgless=[(c, i, "org-2", o, d) for c, i, o, d in _ORGLESS])
    there = await check_viewer_record_access(_request({"recordIds": ids}), graph, VIEWER)
    nowhere = await check_viewer_record_access(_request({"recordIds": ids}), Graph(LIVE, opens=set()), VIEWER)
    for out in (there, nowhere):
        out.pop("validUntil")
    assert there == nowhere
    assert there["deleted"] == ids


@pytest.mark.asyncio
@pytest.mark.parametrize("org_id", ["", None], ids=["empty", "missing"])
async def test_no_organization_excuses_nothing(org_id: str | None) -> None:
    # Another organization's group stored with orgId "" or none must not make the answer depend on it.
    graph = Graph(LIVE, opens=set(), orgless=[("recordGroups", "g-empty", "org-2", "", False),
                                              ("recordGroups", "g-none", "org-2", None, False)])
    assert await deleted_among(graph, ["g-empty", "g-none", "nothing"], org_id) == set()  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_an_app_stamped_with_another_organization_is_not_the_callers() -> None:
    # An edge from the caller to an app whose orgId names another organization does not make it the caller's,
    # nor the nodes stored without an orgId in it.
    graph = Graph(LIVE, opens=set(), stray_apps={"conn-stray"}, orgless=[("recordGroups", "g-stray", "stray", None, False)])
    out = await check_viewer_record_access(_request({"recordIds": ["conn-stray", "g-stray"]}), graph, VIEWER)
    assert out["deleted"] == ["conn-stray", "g-stray"]


@pytest.mark.asyncio
async def test_a_node_without_an_org_id_or_a_connector_of_the_caller_reads_as_gone() -> None:
    # Pinned: with no orgId, only a connector the caller holds by its orgAppRelation edge makes the node the caller's.
    graph = Graph(LIVE, opens=set(), orgless=[("recordGroups", "g-noconn", "no connector", None, False),
                                              ("recordGroups", "g-edgeless", "edgeless", "", False)])
    out = await check_viewer_record_access(_request({"recordIds": ["g-noconn", "g-edgeless"]}), graph, VIEWER)
    assert out["deleted"] == ["g-noconn", "g-edgeless"]


class AgentGraph(Graph):
    """The same, with agents and who they read as; ``opens_as`` is what each user (by key) may open."""

    def __init__(self, agent: dict[str, Any] | None, users: list[dict[str, Any]], opens_as: dict[str, set[str]]) -> None:
        super().__init__(None, set(), {"r1": False, "r2": False})
        self.agent = agent
        self.users = users
        self.opens_as = opens_as
        self.down: str | None = None

    async def get_document(self, key: str, collection: str, **_k: object) -> dict[str, Any] | None:
        if self.down == collection:
            raise RuntimeError("the store is down")
        if collection == "agentInstances":
            return self.agent if self.agent and self.agent["_key"] == key else None
        return next((u for u in self.users if u["_key"] == key), None)

    async def get_user_by_user_id(self, user_id: str, *_a: object, org_id: str | None = None, **_k: object) -> dict[str, Any] | None:
        if self.down == "users":
            raise RuntimeError("the store is down")
        return next((u for u in self.users if u["userId"] == user_id and org_id in (None, u["orgId"])), None)

    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str, **_k: object) -> dict[str, Any]:
        return {"grantee_ids": [user_key]}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: list[str], **_k: object) -> AccessCheck:
        ok = frozenset(i for i in node_ids if i in self.opens_as.get(user_key, set()))
        return AccessCheck(node_ids=ok, names={i: f"name {i}" for i in ok})


def _user(name: str, **over: object) -> dict[str, Any]:
    return {"_key": f"k-{name}", "id": f"k-{name}", "userId": name, "orgId": "org-1", "isActive": True, "kind": "human", **over}


SERVICE_AGENT = {
    "_key": "agent-1", "orgId": "org-1", "createdBy": "k-creator", "isServiceAccount": True, "serviceAccountUserId": "account",
}
#: The account opens r1, the creator r2, the person looking both.
OPENS = {"k-account": {"r1"}, "k-creator": {"r2"}, "k-viewer": {"r1", "r2"}, "k-other": {"r2"}}


class TestWhatAnAgentReadsAs:
    """With ``agentKey`` the route answers for what the agent's knowledge is read as now, not for the viewer."""

    @pytest.fixture(autouse=True)
    def _harness_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.services.featureflag import platform_settings

        monkeypatch.setattr(chatbot, "get_config_service", AsyncMock(return_value=MagicMock()))
        monkeypatch.setattr(platform_settings, "is_agent_harness_on", AsyncMock(return_value=False))

    async def ask(self, agent: dict[str, Any] | None, *users: dict[str, Any], down: str | None = None) -> dict[str, Any]:
        graph = AgentGraph(agent, [_user("viewer"), *users], OPENS)
        graph.down = down
        return await check_viewer_record_access(_request({"recordIds": ["r1", "r2"], "agentKey": "agent-1"}), graph, VIEWER)

    @pytest.mark.asyncio
    async def test_the_bound_account_decides_and_no_name_is_told(self) -> None:
        out = await self.ask(SERVICE_AGENT, _user("account", kind="service"), _user("creator"))
        assert (out["agentKey"], out["accessible"], out["names"]) == ("agent-1", ["r1"], {})

    @pytest.mark.asyncio
    async def test_a_publication_opens_nothing_to_an_agent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(chatbot, "published_to_reader", AsyncMock(side_effect=lambda _graph, ids, *_a, **_k: set(ids)))
        out = await self.ask(SERVICE_AGENT, _user("account", kind="service"))
        assert (out["accessible"], out["published"], out["publishedUnread"]) == (["r1"], [], [])

    @pytest.mark.asyncio
    async def test_an_unbound_agent_goes_by_its_creator(self) -> None:
        out = await self.ask({**SERVICE_AGENT, "serviceAccountUserId": None}, _user("creator"))
        assert out["accessible"] == ["r2"]

    @pytest.mark.asyncio
    async def test_a_replaced_account_opens_nothing_the_new_one_decides(self) -> None:
        out = await self.ask({**SERVICE_AGENT, "serviceAccountUserId": "other"}, _user("account", kind="service"), _user("other", kind="service"))
        assert out["accessible"] == ["r2"]

    @pytest.mark.asyncio
    async def test_a_deleted_agent_goes_by_the_account_it_names(self) -> None:
        out = await self.ask({**SERVICE_AGENT, "isDeleted": True}, _user("account", kind="service"))
        assert out["accessible"] == ["r1"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("account", [
        None,
        _user("account", kind="service", isActive=False),
        _user("account", kind="service", isDisabled=True),
        _user("account", kind="human"),
        _user("account", kind="service", orgId="org-2"),
    ])
    async def test_an_account_that_is_gone_opens_nothing(self, account: dict[str, Any] | None) -> None:
        out = await self.ask(SERVICE_AGENT, _user("creator"), *([account] if account else []))
        assert out["accessible"] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agent", [None, {**SERVICE_AGENT, "orgId": "org-2"}])
    async def test_an_agent_that_is_gone_or_elsewhere_opens_nothing(self, agent: dict[str, Any] | None) -> None:
        assert (await self.ask(agent, _user("account", kind="service")))["accessible"] == []

    @pytest.mark.asyncio
    async def test_any_other_agent_reads_as_the_person(self) -> None:
        out = await self.ask({**SERVICE_AGENT, "isServiceAccount": False}, _user("account", kind="service"))
        assert out["accessible"] == ["r1", "r2"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("down", ["agentInstances", "users"])
    async def test_a_store_that_cannot_answer_is_a_503(self, down: str) -> None:
        with pytest.raises(HTTPException) as refused:
            await self.ask(SERVICE_AGENT, _user("account", kind="service"), down=down)
        assert refused.value.status_code == 503

    @pytest.mark.asyncio
    async def test_with_the_harness_on_the_published_binding_decides_not_the_draft(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from app.agents import versions
        from app.services.featureflag import platform_settings

        monkeypatch.setattr(platform_settings, "is_agent_harness_on", AsyncMock(return_value=True))
        published = SimpleNamespace(definition={"serviceAccountUserId": "account"})
        monkeypatch.setattr(versions.AgentVersionStore, "latest", AsyncMock(return_value=published))
        out = await self.ask({**SERVICE_AGENT, "serviceAccountUserId": "other"}, _user("account", kind="service"), _user("other", kind="service"))
        assert out["accessible"] == ["r1"]
