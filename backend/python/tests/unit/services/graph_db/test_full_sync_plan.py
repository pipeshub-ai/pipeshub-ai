"""The full-sync delete reads: the plan, the records to keep, and the records nobody holds a grant on. The rules are
shared (``full_sync_unlink``) and run on the generic primitives; these check them on fakes, and the cleanup contract
(``tests/cleanup_contract``) runs them on every real backend."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames, OriginTypes
from app.services.graph_db.common.full_sync_unlink import (
    plan_unseen,
    records_to_keep,
    records_without_grants,
    unlink_missed,
    unseen_records_to_keep,
)

RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.RECORD_GROUPS.value


class FakeGraph:
    """The primitives the shared rules read: the connector's app, records by key, child edges, granting edges."""

    def __init__(self, records: dict[str, dict[str, Any]], children: dict[str, list[str]] | None = None,
                 granted: set[str] | None = None, app_org: str | None = "o1") -> None:
        self.records, self.children, self.granted, self.app_org = records, children or {}, granted or set(), app_org
        self.edge_calls: list = []

    async def get_document(self, key: str, collection: str, transaction: str | None = None, **_: Any) -> dict | None:  # noqa: ANN401
        return {"_key": key, "orgId": self.app_org} if self.app_org and collection == CollectionNames.APPS.value else None

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], **_: Any) -> list[dict]:  # noqa: ANN401
        return [{"_key": k, **self.records[k]} for k in values if k in self.records]

    async def edge_neighbors(self, collection: str, keys: list[str], *, match: Any, **_: Any) -> dict:  # noqa: ANN401
        self.edge_calls.append(match)
        return {k: [f"{RECORDS}/{c}" for c in self.children[k]] for k in keys if k in self.children}

    async def keys_with_edges(self, collection: str, keys: list[str], *, match: Any, **_: Any) -> set[str]:  # noqa: ANN401
        self.edge_calls.append(match)
        return {k for k in keys if k in self.granted}


def _record(**fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"connectorId": "c1", "orgId": "o1", "isDeleted": False, "origin": "CONNECTOR", **fields}


@pytest.mark.asyncio
async def test_unseen_records_to_keep_parent_of_seen_child() -> None:
    g = FakeGraph({"parent": _record(), "parent-of-unseen": _record(), "trashed": _record(isDeleted=True),
                   "upload": _record(origin=OriginTypes.UPLOAD.value), "gone": _record(isDeleted=None),
                   "other-org": _record(orgId="o2", isDeleted=True)},
                  children={"parent": ["seen-child"], "parent-of-unseen": ["gone"]})
    unseen = {"parent", "parent-of-unseen", "trashed", "upload", "gone", "other-org"}
    # Another org's record carrying this connector's id is never offered for deletion.
    assert await unseen_records_to_keep(g, "c1", sorted(unseen), unseen) == {"parent", "trashed", "upload", "other-org"}
    [children] = g.edge_calls
    assert (children.direction, children.other_collection, children.relationship_types) == ("out", RECORDS, ("PARENT_CHILD", "ATTACHMENT"))


@pytest.mark.asyncio
async def test_a_gone_connector_keeps_every_record_and_offers_none() -> None:
    g = FakeGraph({"r": _record()}, app_org=None)
    assert await unseen_records_to_keep(g, "c1", ["r"], {"r"}) == {"r"}
    assert await records_without_grants(g, "c1", ["r"]) == []


@pytest.mark.asyncio
async def test_records_without_grants_counts_a_grant_or_an_inherit_and_stays_in_the_org() -> None:
    records = {f"r{i}": _record() for i in range(1500)}
    records["foreign"] = _record(orgId="o2")
    records["legacy"] = {k: v for k, v in _record().items() if k != "orgId"}
    g = FakeGraph(records, granted={f"r{i}" for i in range(1500) if i != 2})
    got = await records_without_grants(g, "c1", [*records])
    assert got == ["r2", "legacy"]
    assert len(g.edge_calls) == 2, "batches of 1000"
    assert {(m.collection, m.direction) for m in g.edge_calls[0]} == {
        (CollectionNames.PERMISSION.value, "in"), (CollectionNames.INHERIT_PERMISSIONS.value, "out")}


@pytest.mark.asyncio
async def test_plan_returns_unlink_and_outside_window() -> None:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    g = FakeGraph({"seen": _record(), "old": _record(sourceCreatedAtTimestamp=10), "new": _record(sourceCreatedAtTimestamp=5000),
                   "trashed": _record(isDeleted=True, sourceCreatedAtTimestamp=5000)})
    g.collect_connector_entities = AsyncMock(return_value={
        "record_keys": ["seen", "old", "new", "trashed"], "record_group_keys": ["g"], "group_keys": [], "role_keys": [],
    })
    plan = await IGraphDBProvider.plan_nodes_missed_by_full_sync(g, "c1", {RECORDS: {"seen"}}, window_start_ms=1000)
    assert sorted(plan.unlink[RECORDS]) == ["new", "trashed"] and plan.unlink[GROUPS] == ["g"]
    assert plan.outside_window[RECORDS] == ["old"]
    assert plan.live_records == 3


@pytest.mark.asyncio
async def test_plan_unseen_matches_split_by_window() -> None:
    collected = {"record_keys": ["a", "b"], "record_group_keys": [], "group_keys": ["g"], "role_keys": []}
    unlink, outside, live = await plan_unseen(
        AsyncMock(return_value=collected), AsyncMock(return_value={}), {RECORDS: {"a"}}, None, (),
    )
    assert unlink == [f"{RECORDS}/b", f"{CollectionNames.GROUPS.value}/g"] and outside == [] and live == 0


@pytest.mark.asyncio
async def test_plan_unseen_counts_nothing_when_every_record_was_seen() -> None:
    collected = {"record_keys": ["a"], "record_group_keys": [], "group_keys": [], "role_keys": []}
    fields = AsyncMock(return_value={})
    _, _, live = await plan_unseen(AsyncMock(return_value=collected), fields, {RECORDS: {"a"}}, None, (), count_live=True)
    assert live == 0
    fields.assert_not_awaited()


def test_records_to_keep_skips_rows_without_id() -> None:
    assert records_to_keep([{"id": None, "isDeleted": True}], set()) == set()


class UnlinkGraph:
    """What the unlink reads (the connector's entities, the window fields) and the edge delete it asks for."""

    def __init__(self, fail: list[str] | None = None, error: Exception | None = None, trashed: tuple[str, ...] = ()) -> None:
        self.deletes: list[tuple[list[str], list[str]]] = []
        self.fail, self.error, self.trashed = fail or [], error, trashed

    async def collect_connector_entities(self, connector_id: str, transaction: str | None = None) -> dict:
        if self.error:
            raise self.error
        return {"record_keys": ["seen", "gone", "old", *self.trashed], "record_group_keys": ["g"], "group_keys": [], "role_keys": []}

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], **_: Any) -> list[dict]:  # noqa: ANN401
        created = {"gone": 2_000, "old": 10, "g": 2_000}
        return [{"_key": k, "sourceCreatedAtTimestamp": created.get(k, 2_000), "isDeleted": k in self.trashed,
                 "isDeletedAtSource": k in self.trashed} for k in values]

    async def delete_edges_of_nodes(self, node_ids: list[str], edge_collections: list[str], *, transaction: str | None = None) -> tuple[int, list[str]]:
        self.deletes.append((sorted(node_ids), list(edge_collections)))
        return len(node_ids), self.fail if edge_collections == [CollectionNames.PERMISSION.value] else []


@pytest.mark.asyncio
async def test_the_unlink_cuts_the_full_sync_edges_of_the_missed_and_only_the_grants_outside_the_window() -> None:
    from app.services.graph_db.common.full_sync_unlink import FULL_SYNC_EDGE_COLLECTIONS

    g = UnlinkGraph()
    assert await unlink_missed(g, "c1", {RECORDS: ["seen"]}, window_start_ms=1_000, windowed_group_types=()) == (3, True)
    assert g.deletes == [([f"{GROUPS}/g", f"{RECORDS}/gone"], list(FULL_SYNC_EDGE_COLLECTIONS)),
                         ([f"{RECORDS}/old"], [CollectionNames.PERMISSION.value])]
    assert (await unlink_missed(UnlinkGraph(fail=["permission"]), "c1", {}, window_start_ms=1_000, windowed_group_types=()))[1] is False


@pytest.mark.asyncio
async def test_the_unlink_keeps_the_edges_of_records_in_the_trash_and_their_kept_groups() -> None:
    g = UnlinkGraph(trashed=("trashed", "g"))
    await unlink_missed(g, "c1", {RECORDS: ["seen"]}, window_start_ms=None, windowed_group_types=())
    assert g.deletes[0][0] == [f"{RECORDS}/gone", f"{RECORDS}/old"]


@pytest.mark.asyncio
async def test_a_failed_unlink_answers_false_and_a_missing_org_raises() -> None:
    from app.core.org_context import MissingOrgContext

    assert await unlink_missed(UnlinkGraph(error=RuntimeError("down")), "c1", {}, window_start_ms=None, windowed_group_types=()) == (0, False)
    with pytest.raises(MissingOrgContext):
        await unlink_missed(UnlinkGraph(error=MissingOrgContext("no org")), "c1", {}, window_start_ms=None, windowed_group_types=())
