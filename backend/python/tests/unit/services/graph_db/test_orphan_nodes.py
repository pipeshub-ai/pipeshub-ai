"""The orphan sweep (``common/orphan_nodes.sweep_orphan_page``, the body of ``delete_orphan_nodes`` on every backend) on a
fake graph: which nodes of a page go, what is asked of the primitives, and that dry-run deletes nothing. The primitives
themselves run on real stores in the cleanup contract (``tests/cleanup_contract``)."""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.common.orphan_nodes import pick_orphans, sweep_orphan_page
from app.services.graph_db.conditions import EdgeSpec

ORG = "org-1"
OLD = 1_000
CUTOFF = 5_000
NOW = 10_000
CATEGORIES = CollectionNames.CATEGORIES.value
USERS = CollectionNames.USERS.value
PEOPLE = CollectionNames.PEOPLE.value
ORGS = CollectionNames.ORGS.value


def _row(key: str, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"id": key, "blocking": 0, "isMergeWinner": False, "createdAtTimestamp": OLD, **fields}


class FakeGraph:
    """Answers a page of ``rows``; ``blocking`` rows have a keeping edge, a ``loserOf`` row names a merge winner."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.calls, self.deleted_args = rows, [], []

    async def get_documents_paginated(self, collection: str, **kw: Any) -> list[dict]:  # noqa: ANN401
        self.calls.append(("page", collection, kw))
        return [{"_key": r["id"], **{k: v for k, v in r.items() if k not in ("id", "blocking", "isMergeWinner")}}
                for r in self.rows]

    async def keys_with_edges(self, collection: str, keys: list[str], **kw: Any) -> set[str]:  # noqa: ANN401
        self.calls.append(("edges", collection, kw))
        return {r["id"] for r in self.rows if r["blocking"]}

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[str], **_: Any) -> list[dict]:  # noqa: ANN401
        return [{"mergedInto": r["id"], "orgId": ORG} for r in self.rows if r["isMergeWinner"]]

    async def delete_nodes_if(self, collection: str, keys: list[str], **kw: Any) -> list[str]:  # noqa: ANN401
        self.calls.append(("delete", collection, kw))
        self.deleted_args.append(keys)
        return list(keys)

    async def get_existing_keys(self, collection: str, keys: list[str]) -> set[str]:
        return set()


async def _sweep(graph: FakeGraph, collection: str, *, dry_run: bool = False, legacy: bool = False, limit: int = 10) -> dict:
    return await sweep_orphan_page(graph, ORG, collection, older_than_ms=CUTOFF, after_key=None, limit=limit,
                                   dry_run=dry_run, include_legacy_stub_users=legacy)


def _call(graph: FakeGraph, kind: str) -> tuple:
    return next(c for c in graph.calls if c[0] == kind)


@pytest.mark.asyncio
@pytest.mark.parametrize(("after_key", "sent"), [(None, ""), ("c7", "c7")])
async def test_every_page_is_read_from_a_key_so_the_index_gives_its_order(after_key: str | None, sent: str) -> None:
    """Without a key to start after, Neo4j read and sorted every node of the organisation for the first page."""
    g = FakeGraph([])
    await sweep_orphan_page(g, ORG, CATEGORIES, older_than_ms=CUTOFF, after_key=after_key, limit=10, dry_run=True)
    asked = _call(g, "page")[2]
    assert asked["after_key"] == sent and asked["sort_field"] == "_key" and asked["filters"] == {"orgId": ORG}


@pytest.mark.asyncio
async def test_taxonomy_orphan_older_than_cutoff_goes_through_the_taxonomy_rule() -> None:
    g = FakeGraph([_row("c1")])
    page = await _sweep(g, CATEGORIES)
    assert page["deleted"] == ["c1"] and page["examined"] == 1 and page["next_key"] is None
    link = EdgeSpec(CollectionNames.BELONGS_TO_CATEGORY.value, "in", CollectionNames.RECORDS.value)
    assert _call(g, "edges")[2]["match"] == [link]
    delete = _call(g, "delete")
    assert delete[1] == CATEGORIES and delete[2]["unless_edges"] == [link]
    assert {(c.field, c.op, c.value) for c in delete[2]["conditions"]} == {
        ("orgId", "eq", ORG), ("mergedInto", "is_null", None), ("updatedAtTimestamp", "null_or_le", CUTOFF - 1)}


@pytest.mark.asyncio
async def test_the_delete_checks_the_age_again() -> None:
    """A node written again after the page read (its keeping edge comes next) is not deleted."""
    g = FakeGraph([_row("p1")])
    await _sweep(g, PEOPLE)
    assert ("updatedAtTimestamp", "null_or_le", CUTOFF - 1) in {(c.field, c.op, c.value) for c in _call(g, "delete")[2]["conditions"]}


@pytest.mark.asyncio
async def test_dry_run_deletes_nothing() -> None:
    for coll in (CATEGORIES, PEOPLE):
        g = FakeGraph([_row("n1")])
        page = await _sweep(g, coll, dry_run=True)
        assert page["deleted"] == ["n1"]
        assert g.deleted_args == []


@pytest.mark.asyncio
async def test_node_with_edge_kept_and_recent_node_kept() -> None:
    g = FakeGraph([_row("linked", blocking=1), _row("fresh", createdAtTimestamp=NOW), _row("orphan")])
    page = await _sweep(g, PEOPLE)
    assert page["deleted"] == ["orphan"]
    assert g.deleted_args == [["orphan"]]
    delete = _call(g, "delete")[2]
    assert delete["unless_edges"] == [EdgeSpec()] and delete["ignore_edges"] == []


@pytest.mark.asyncio
async def test_only_the_orgs_external_organisations_are_read() -> None:
    g = FakeGraph([])
    await _sweep(g, ORGS)
    assert _call(g, "page")[2]["filters"] == {"isExternal": True, "parentOrgId": ORG}
    g = FakeGraph([])
    await _sweep(g, PEOPLE)
    assert _call(g, "page")[2]["filters"] == {"orgId": ORG}


@pytest.mark.asyncio
async def test_stub_user_requires_marker_unless_legacy_and_its_org_edge_does_not_keep_it() -> None:
    rows = [
        _row("stub", isActive=False, connectorStub=True),
        _row("legacy", isActive=False),
        _row("person", isActive=False, kind="human"),
        _row("claimed", isActive=False, connectorStub=False),
        _row("active", isActive=True, connectorStub=True),
        _row("deleted", isActive=False, connectorStub=True, isDeleted=True),
    ]
    g = FakeGraph(rows)
    page = await _sweep(g, USERS)
    assert page["deleted"] == ["stub"] and page["legacy_candidates"] == 1
    to_org = EdgeSpec(CollectionNames.BELONGS_TO.value, "out", ORGS)
    assert _call(g, "edges")[2]["ignore"] == [to_org]
    delete = _call(g, "delete")[2]
    assert delete["ignore_edges"] == [to_org]
    assert {(c.field, c.op) for c in delete["conditions"]} == {
        ("orgId", "eq"), ("updatedAtTimestamp", "null_or_le"), ("isActive", "not_true"), ("connectorStub", "not_false"),
        ("isDeleted", "not_true"), ("deletedAt", "is_null")}
    g = FakeGraph(rows)
    page = await _sweep(g, USERS, legacy=True)
    assert page["deleted"] == ["stub", "legacy"] and page["legacy_candidates"] == 0


@pytest.mark.asyncio
async def test_merge_winner_kept() -> None:
    g = FakeGraph([_row("w", isMergeWinner=True), _row("c")])
    page = await _sweep(g, CATEGORIES)
    assert page["deleted"] == ["c"]


@pytest.mark.asyncio
async def test_full_page_names_next_key() -> None:
    g = FakeGraph([_row("a", blocking=1), _row("b", blocking=1)])
    page = await _sweep(g, PEOPLE, limit=2)
    assert page["next_key"] == "b" and page["deleted"] == []


def test_pick_orphans_skips_merge_losers_winners_and_untimed_nodes() -> None:
    rows = [
        _row("loser", mergedInto="w"), _row("winner", isMergeWinner=True),
        {"id": "untimed", "blocking": 0}, _row("updated-late", updatedAtTimestamp=NOW), _row("ok"),
    ]
    assert pick_orphans(CATEGORIES, rows, CUTOFF, include_legacy_stub_users=False) == (["ok"], 0)


def test_a_pen_of_a_custom_source_is_no_orphan() -> None:
    rows = [_row("pen", pushAddress="a@x.io"), _row("person")]
    assert pick_orphans(PEOPLE, rows, CUTOFF, include_legacy_stub_users=False) == (["person"], 0)


def test_unknown_collection_is_refused() -> None:
    from app.services.graph_db.common.orphan_nodes import check_orphan_collection

    with pytest.raises(ValueError, match="records"):
        check_orphan_collection(CollectionNames.RECORDS.value)


@pytest.mark.asyncio
async def test_the_taxonomy_rule_leaves_merge_winners_and_other_collections() -> None:
    from app.services.graph_db.common.orphan_nodes import delete_unlinked_taxonomy

    g = FakeGraph([_row("w", isMergeWinner=True), _row("c")])
    assert await delete_unlinked_taxonomy(g, ORG, {CATEGORIES: ["w", "c"]}) == 1
    assert g.deleted_args == [["c"]]
    assert await delete_unlinked_taxonomy(g, "", {CATEGORIES: ["c"]}) == 0
    with pytest.raises(ValueError, match="taxonomy"):
        await delete_unlinked_taxonomy(g, ORG, {PEOPLE: ["p"]})
