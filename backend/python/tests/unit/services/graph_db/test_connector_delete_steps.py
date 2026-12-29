"""Emptying a connector before its app goes: the order of the steps, what a stop leaves, and a step that meets another writer.

How much a statement takes on the real stores: tests/integration/graph_db/test_connector_delete_steps_real_backends.py.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.neo4j import (
    collection_to_label,
    edge_collection_to_relationship,
)
from app.services.graph_db.arango.connector_delete import DELETE_NOTES, EDGES_PER_DELETE
from app.services.graph_db.common import connector_delete
from app.services.graph_db.common.cascade_retry import CASCADE_ATTEMPTS
from app.services.graph_db.common.connector_delete import (
    PEOPLE_LINKS,
    RECORD_GROUP_IDS,
    VIRTUAL_RECORD_IDS,
    Emptied,
    EmptiesConnectors,
    cut_by_links,
)
from app.services.graph_db.conditions import EQ, Cond, EdgeSpec
from app.services.graph_db.neo4j import connector_delete as neo4j_steps
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.store_deadline import store_timeout
from tests.unit.services.graph_db.test_neo4j_connector_delete_phases import (
    _memory_bound_provider,
    _provider,
)
from tests.unit.services.graph_db.test_stage_state_provider import (
    _arango,
    _connector_delete_ready,
)

if TYPE_CHECKING:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

ORG, CONNECTOR = "org1", "c1"


class Memory(EmptiesConnectors):
    """The steps' statements on plain dicts. ``stop_at`` ends the process around one of them: a whole number before it, one and a half
    after the first (its effect stays, its answer is lost)."""

    _delete_page_size = 3

    def __init__(self, records: int = 8, groups: int = 4) -> None:
        self.logger = MagicMock()
        self.records = {f"r{i}": {"id": f"r{i}", "ref": f"r{i}", "virtualRecordId": f"v{i % 6}"} for i in range(records)}
        self.named = {"recordGroups": [f"g{i}" for i in range(groups)], "groups": ["ug"], "roles": ["ro"], "syncPoints": ["s1", "s2"], "sourceAccounts": ["sa"]}
        self.topics = {**{f"t{i}": {f"r{i}"} for i in range(records)}, "shared": {"r0", "another connector's"}}
        self.people = {**{f"p{i}": {f"r{i}"} for i in range(records)}, "member": {"ug"}, "outsider": {"g0", CONNECTOR}, "known": {"r0", "another connector's"}}
        self.notes: dict[str, dict] = {}
        self.app_links = self.states = self.blocks = 2
        self.calls, self.stop_at = 0, float("inf")
        self.steps: list[str] = []

    async def _step(self, name: str, effect) -> object:
        self.calls += 1
        self.steps.append(name)
        if self.stop_at <= self.calls:
            raise ConnectionError(f"stopped before {name}")
        done = effect()
        if self.stop_at < self.calls + 1:
            raise ConnectionError(f"stopped after {name}")
        return done

    async def _read_notes(self, _connector_id) -> list:
        return await self._step("read notes", lambda: list(self.notes.values()))

    async def _write_notes(self, _connector_id, _org_id, notes) -> None:
        await self._step("note", lambda: self.notes.update({n["id"]: n for n in notes}))

    async def _drop_notes(self, _connector_id, note_ids=None) -> None:
        await self._step("drop notes", lambda: [self.notes.pop(i, None) for i in note_ids])

    async def log_scope_deletion(self, _org_id, _scope, _connector_id) -> None:
        await self._step("log row", lambda: None)

    async def delete_blocks_by_connector_id(self, _connector_id) -> int:
        def take() -> int:
            gone, self.blocks = self.blocks, 0
            return gone
        return await self._step("blocks", take)

    async def _connector_page(self, collection, _connector_id) -> list:
        rows = list(self.records.values()) if collection == "records" else [{"id": i, "ref": i} for i in self.named.get(collection, [])]
        return await self._step(f"page of {collection}", lambda: rows[:self._delete_page_size])

    async def _labels_of(self, page) -> dict:
        ids = {row["id"] for row in page}
        return await self._step("labels", lambda: {"topics": found} if (found := [t for t, linked in self.topics.items() if linked & ids]) else {})

    async def _remove_page(self, collection, _connector_id, page, emptied) -> int:
        def take() -> int:
            for row in page:
                if collection == "records":
                    self.records.pop(row["id"], None)
                    for linked in self.topics.values():
                        linked.discard(row["id"])
                else:
                    self.named[collection].remove(row["id"])
                for linked in self.people.values():
                    linked.discard(row["id"])
            return len(page)
        return await self._step(f"remove {collection}", take)

    async def _people_of(self, _collection, ids, link, after) -> list:
        named = lambda: sorted(p for p, linked in self.people.items() if p > after and linked & set(ids))      # noqa: E731
        return await self._step("people", lambda: named()[:1] if link == PEOPLE_LINKS[0] else [])

    async def keys_with_edges(self, collection, keys, *, match) -> set:
        return await self._step("linked", lambda: {k for k in keys if (self.topics if collection == "topics" else self.people).get(k)})

    async def delete_nodes_if(self, collection, keys, *, conditions, unless_edges) -> list:
        assert collection == "person" and unless_edges == (EdgeSpec(),) and Cond("orgId", EQ, ORG) in conditions
        return await self._step("delete people", lambda: [k for k in keys if not self.people.get(k) and self.people.pop(k, None) is not None])

    async def delete_unlinked_taxonomy_nodes(self, _org_id, targets) -> int:
        return await self._step("delete labels", lambda: len([self.topics.pop(k, None) for k in targets["topics"] if not self.topics.get(k)]))

    async def _empty_loose(self, _connector_id, _org_id) -> None:
        await self._step("stage states", lambda: setattr(self, "states", 0))

    async def _loosen_app(self, _connector_id, emptied) -> None:
        def cut() -> None:
            self.app_links = 0
            self.people.get("outsider", set()).discard(CONNECTOR)
        await self._step("app links", cut)

    async def empty(self, stop_at: float = float("inf")) -> Emptied:
        self.calls, self.stop_at, emptied = 0, stop_at, Emptied()
        try:
            await self._empty_connector(CONNECTOR, ORG, emptied, keep_virtual_record_ids=True)
        finally:
            self.emptied = emptied
        return emptied

    def left(self) -> list[object]:
        return [x for x in (self.records, [n for ids in self.named.values() for n in ids], self.app_links, self.states, self.blocks, self.topics.keys() - {"shared"}, self.people.keys() - {"known"}) if x]

    def noted(self, kind: str) -> set[str]:
        return {i for n in self.notes.values() if n["kind"] == kind for i in n["ids"]}


async def test_a_stop_around_any_step_is_finished_by_the_next_call() -> None:
    whole = Memory()
    await whole.empty()
    assert whole.left() == [] and whole.topics == {"shared": {"another connector's"}} and whole.people == {"known": {"another connector's"}}

    for stop_at in (n / 2 for n in range(2, 2 * whole.calls + 2)):
        store = Memory()
        try:
            await store.empty(stop_at)
        except ConnectionError:
            untouched = len(store.records) == 8 and store.blocks
            assert store.emptied.started or untouched, stop_at
        await store.empty()
        assert store.left() == [], f"left after a stop at {stop_at} ({store.steps[-1]})"
        assert store.topics == {"shared": {"another connector's"}} and store.people == {"known": {"another connector's"}}, stop_at
        assert store.noted(RECORD_GROUP_IDS) == {f"g{i}" for i in range(4)}, stop_at
        assert store.noted(VIRTUAL_RECORD_IDS) == {f"v{i}" for i in range(6)}, stop_at


async def test_the_log_of_deletes_gets_the_connectors_row_before_anything_goes() -> None:
    """The nodes go without a row each, so a stop after the first of them must not leave the log without a word."""
    store = Memory()
    whole = store.left()

    async def log_scope_deletion(org_id: str, scope: str, connector_id: str) -> None:
        assert (org_id, scope, connector_id) == (ORG, "connector", CONNECTOR) and store.left() == whole
        store.steps.append("row")

    store.log_scope_deletion = log_scope_deletion
    await store.empty()
    assert store.steps.count("row") == 1


async def test_labels_that_cannot_be_deleted_are_tried_again_at_the_end_and_never_fail_the_delete() -> None:
    store = Memory()
    real, tries = store.delete_unlinked_taxonomy_nodes, []

    async def refused(org_id, targets) -> int:
        tries.append(targets)
        if len(tries) <= 3:
            raise RuntimeError("held")
        return await real(org_id, targets)

    store.delete_unlinked_taxonomy_nodes = refused
    await store.empty()
    assert store.left() == []

    store = Memory()
    store.delete_unlinked_taxonomy_nodes = AsyncMock(side_effect=RuntimeError("held"))
    await store.empty()
    assert store.records == {} and len(store.topics) == 9
    assert store.logger.warning.call_count + store.logger.error.call_count + store.logger.log.call_count == 1


async def test_people_that_cannot_be_deleted_never_fail_the_delete() -> None:
    store = Memory()
    store.delete_nodes_if = AsyncMock(side_effect=RuntimeError("held"))
    await store.empty()
    assert store.records == {} and not any(store.named.values()) and store.app_links == 0 and "p0" in store.people


async def test_a_page_that_nothing_removes_ends_the_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connector_delete, "_SAME_PAGE_WAITS_S", (0.0, 0.0))
    store = Memory()
    store._remove_page = AsyncMock(return_value=0)
    with pytest.raises(RuntimeError, match="3 records of the connector could not be removed"):
        await store.empty()


async def test_a_page_that_a_rival_delete_is_committing_is_no_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neo4j lists its nodes for some milliseconds more, and this delete finds none of them."""
    monkeypatch.setattr(connector_delete, "_SAME_PAGE_WAITS_S", (0.0, 0.0))
    store = Memory(records=3)
    page_of, remove, looks = store._connector_page, store._remove_page, 0

    async def still_listed(collection, connector_id) -> list:
        nonlocal looks
        looks += collection == "records"
        if looks == 3:      # the page, the same one again, and now the rival has committed
            store.records.clear()
        return await page_of(collection, connector_id)

    async def finds_no_record(collection, connector_id, page, emptied) -> int:
        return 0 if collection == "records" else await remove(collection, connector_id, page, emptied)

    store._connector_page, store._remove_page = still_listed, finds_no_record
    await store.empty()
    assert looks == 4 and not store.records and not any(store.named.values())


async def test_a_sync_that_keeps_writing_is_left_to_the_final_delete() -> None:
    store = Memory(records=1)
    real, written = store._remove_page, 0

    async def and_another(collection, connector_id, page, emptied) -> int:
        nonlocal written
        n = await real(collection, connector_id, page, emptied)
        if collection == "records":
            written += 1
            store.records[f"late{written}"] = {"id": f"late{written}", "ref": f"late{written}"}
        return n

    store._remove_page = and_another
    await store.empty()
    assert 1 <= written < 6 and not any(store.named.values())


def test_a_batch_holds_a_bounded_number_of_nodes_and_links() -> None:
    rows = [{"ref": i, "links": n} for i, n in enumerate([4, 4, 4, 50, 1, 1, 1, 1, 0])]
    batches = [[r["ref"] for r in b] for b in cut_by_links(rows, nodes=3, links=10)]
    assert batches == [[0, 1], [2], [3], [4, 5, 6], [7, 8]]


async def test_nodes_that_together_have_more_links_than_a_transaction_holds_go_in_several() -> None:
    """Neo4j refuses the whole delete otherwise, and at every retry again: each node alone would have fitted."""
    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider._delete_in_halves = AsyncMock(side_effect=lambda _query, refs, rows, **_: rows.append({"deleted_count": len(refs)}))
    page = [{"ref": f"n{i}", "links": neo4j_steps.LINKS_PER_DELETE // 2} for i in range(5)]

    assert await provider._remove_where("Record", "true", {}, page) == 5

    assert [call.args[1] for call in provider._delete_in_halves.await_args_list] == [["n0", "n1"], ["n2", "n3"], ["n4"]]


# ---- ArangoDB: a document or an edge another writer holds --------------------------------------------------------------


@pytest.fixture
def waits(monkeypatch) -> AsyncMock:
    wait = AsyncMock()
    monkeypatch.setattr("app.services.graph_db.arango.connector_delete.cascade_backoff", wait)
    return wait


async def test_a_held_document_is_tried_again_until_it_is_gone(waits) -> None:
    provider = _arango()
    provider.http_client.execute_aql = AsyncMock(side_effect=[["a", "c"], ["b"]])
    provider.get_existing_keys = AsyncMock(return_value={"b"})
    assert await provider._remove_keys("records", ["a", "b", "c", "a"]) == 3
    assert provider.http_client.execute_aql.await_args.args[1]["keys"] == ["b"]
    waits.assert_awaited_once()

    provider.http_client.execute_aql = AsyncMock(return_value=[])
    with pytest.raises(RuntimeError, match="1 document"):
        await provider._remove_keys("records", ["b"])
    assert provider.http_client.execute_aql.await_count == CASCADE_ATTEMPTS


async def test_one_gone_already_is_no_failure(waits) -> None:
    provider = _arango()
    provider.http_client.execute_aql = AsyncMock(return_value=["a"])
    provider.get_existing_keys = AsyncMock(return_value=set())
    assert await provider._remove_keys("records", ["a", "b"]) == 1
    waits.assert_not_awaited()


async def test_a_removed_record_and_the_tombstone_of_its_values_are_one_statement(waits, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.graph_db.arango.arango_http_provider._aql_remove_record_values",
        lambda collection: "LET tombstone = 1" if collection == "records" else "",
    )
    provider = _arango()
    provider.http_client.execute_aql = AsyncMock(return_value=["a", None])      # a skipped document: a row without a key
    provider.get_existing_keys = AsyncMock(return_value=set())
    assert await provider._remove_keys("records", ["a", "b"]) == 1
    assert "LET tombstone = 1 RETURN OLD._key" in provider.http_client.execute_aql.await_args.args[0]
    await provider._remove_keys("roles", ["a", "b"])
    assert "LET" not in provider.http_client.execute_aql.await_args.args[0]


async def test_edges_go_in_slices_and_a_held_one_is_waited_for(waits) -> None:
    provider = _arango()
    provider._node_edge_collections = AsyncMock(return_value=["permission", "belongsTo"])
    full = EDGES_PER_DELETE
    provider.http_client.execute_aql = AsyncMock(side_effect=[
        [[[full, full], [2, 2]]],      # permission may hold more
        [[[3, 2]]],      # one is held
        [[[1, 0]]],      # still
        [[[1, 1]]],
    ])
    assert await provider._clear_edges(["groups/g1"]) == full + 2 + 2 + 1
    asked = ["belongsTo" in c.args[0] for c in provider.http_client.execute_aql.await_args_list]
    assert asked == [True, False, False, False]
    waits.assert_awaited_once()

    provider.http_client.execute_aql = AsyncMock(return_value=[[[1, 0]]])
    with pytest.raises(RuntimeError, match="permission"):
        await provider._clear_edges(["groups/g1"])


async def test_the_notes_have_a_collection_before_the_first_one_is_written() -> None:
    """A store whose schema step ran in an earlier version has none, and a delete must not fail for it."""
    provider = _arango()
    provider.http_client.collection_exists = AsyncMock(side_effect=[False, True])
    assert await provider._read_notes(CONNECTOR) == [] and await provider._read_notes(CONNECTOR) == []
    provider.http_client.create_collection.assert_awaited_once_with(DELETE_NOTES)
    provider.http_client.ensure_persistent_index.assert_awaited_once_with(DELETE_NOTES, ["connectorId"])

    provider = _arango()
    provider.http_client.collection_exists = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError, match="notes"):
        await provider._read_notes(CONNECTOR)


# ---- Neo4j: a node with more links than a transaction holds -----------------------------------------------------------


async def test_a_late_group_with_very_many_members_goes_like_any_other() -> None:
    """What the late-write sweep and the erase of an organization use: no caller's transaction, any collection but records."""
    provider, _, gone = _memory_bound_provider(fits=500, heavy="g0", links=60_000)
    await provider.delete_nodes_and_edges(["g0", "g1"], "groups")
    assert gone == {"g0", "g1"}

    provider, sizes, gone = _memory_bound_provider(fits=500, heavy="g0", links=60_000)
    with pytest.raises(Exception, match="memory limit"):
        await provider.delete_nodes_and_edges(["g0", "g1"], "groups", transaction="theirs")
    assert sizes == [2] and not gone


def test_a_delete_in_transactions_has_a_row_per_node() -> None:
    """``CALL () { MATCH … DELETE … } IN TRANSACTIONS`` runs its body once: one transaction over everything it matches."""
    texts = {p.name: p.read_text() for p in Path(neo4j_steps.__file__).parent.glob("*.py")}
    assert any("IN TRANSACTIONS" in text for text in texts.values())
    once = {name: found for name, text in texts.items()
            if (found := re.findall(r"CALL\s*(?:\(\s*\))?\s*\{+[^{}]*\bDELETE\b[^{}]*\}+\s*IN TRANSACTIONS", text))}
    assert not once


# ---- both: what the delete around the steps does ----------------------------------------------------------------------


def _both() -> list[Neo4jProvider | ArangoHTTPProvider]:
    arango = _arango()
    _connector_delete_ready(arango)
    neo4j = _provider()
    neo4j._delete_connector_instance = Neo4jProvider._delete_connector_instance.__get__(neo4j)
    neo4j.delete_connector_instance = Neo4jProvider.delete_connector_instance.__get__(neo4j)
    return [neo4j, arango]


@pytest.mark.parametrize("which", [0, 1], ids=["neo4j", "arango"])
async def test_another_orgs_connector_is_not_found(which: int) -> None:
    provider = _both()[which]
    provider.get_document = AsyncMock(return_value={"id": CONNECTOR, "type": "Drive", "orgId": "org2"})
    result = await provider.delete_connector_instance(CONNECTOR, ORG)
    assert result["success"] is False and "not found" in result["error"] and not result.get("partial")
    provider._empty_connector.assert_not_awaited()


@pytest.mark.parametrize("which", [0, 1], ids=["neo4j", "arango"])
async def test_a_delete_whose_first_read_fails_cannot_say_that_nothing_is_gone(which: int) -> None:
    """An earlier call may have stopped part way. On "nothing was deleted" the connector is put back, half empty."""
    provider = _both()[which]
    provider.get_document = AsyncMock(side_effect=ConnectionError("away"))

    result = await provider.delete_connector_instance(CONNECTOR, ORG)
    assert result["success"] is False and result["partial"] is True

    # A caller's transaction undoes what it did.
    result = await provider.delete_connector_instance(CONNECTOR, ORG, transaction="theirs")
    assert result["success"] is False and not result["partial"]


@pytest.mark.parametrize("which", [0, 1], ids=["neo4j", "arango"])
async def test_a_connector_that_held_no_record_does_not_read_the_orgs_type_documents(which: int) -> None:
    """A connector that is created and given up at once: the sweep reads every file, mail and comment of the org."""
    provider = _both()[which]
    provider._delete_nodes_by_keys = AsyncMock(side_effect=lambda _txn, keys, *_a, **_k: (len(keys), 0))
    provider._sweep_orphan_type_docs_for_org = AsyncMock(return_value=0)
    assert (await provider.delete_connector_instance(CONNECTOR, ORG))["success"] is True
    provider._sweep_orphan_type_docs_for_org.assert_not_awaited()

    async def held_some(_connector, _org, emptied: Emptied, **_: object) -> None:
        emptied.removed += Counter(deleted_records_count=2)

    provider._empty_connector = AsyncMock(side_effect=held_some)
    assert (await provider.delete_connector_instance(CONNECTOR, ORG))["deleted_records_count"] == 2
    provider._sweep_orphan_type_docs_for_org.assert_awaited_once_with(ORG)

    # stuck since an earlier version, its records gone: what they led to may still be there
    provider._empty_connector = AsyncMock()
    provider.get_document = AsyncMock(return_value={"id": CONNECTOR, "type": "Drive", "status": "DELETING"})
    assert (await provider.delete_connector_instance(CONNECTOR, ORG))["success"] is True
    assert provider._sweep_orphan_type_docs_for_org.await_count == 2


@pytest.mark.parametrize("which", [0, 1], ids=["neo4j", "arango"])
async def test_a_cancelled_delete_leaves_no_transaction_open(which: int) -> None:
    """A shutdown cancels it: an open one keeps its session on Neo4j, and its locks for a minute on ArangoDB."""
    provider = _both()[which]
    provider._delete_nodes_by_keys = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await provider.delete_connector_instance(CONNECTOR, ORG)
    provider.rollback_transaction.assert_awaited_once()


async def test_a_callers_transaction_keeps_everything_in_it() -> None:
    neo4j, _ = _both()
    assert (await neo4j.delete_connector_instance(CONNECTOR, ORG, transaction="theirs"))["success"] is True
    neo4j._empty_connector.assert_not_awaited()
    neo4j.kh_scope_forget.assert_not_awaited()
    assert neo4j.get_document.await_args.kwargs["transaction"] == "theirs"
    neo4j.delete_blocks_by_connector_id.assert_awaited_once_with(CONNECTOR, transaction="theirs")


async def test_no_neo4j_statement_of_a_delete_waits_without_a_limit() -> None:
    """A statement that waits for a lock another transaction holds has no limit on the server unless it brings one."""
    neo4j, _ = _both()
    limits: list[float | None] = []
    neo4j._empty_connector = AsyncMock(side_effect=lambda *_, **__: limits.append(store_timeout(None)))
    neo4j._delete_connector_with_its_delete_handles = AsyncMock(side_effect=lambda *_: limits.append(store_timeout(None)))
    neo4j.kh_scope_forget = AsyncMock(side_effect=lambda *_: limits.append(store_timeout(None)))
    assert (await neo4j.delete_connector_instance(CONNECTOR, ORG))["success"] is True
    assert limits == [300.0, 300.0, 300.0]
    assert store_timeout(None) is None


async def test_the_neo4j_statement_for_people_uses_the_names_the_graph_has() -> None:
    """Its labels and types are written out: a wrong one matches nothing, and the people stay without a word."""
    neo4j = MagicMock(_delete_page_size=1)
    neo4j.client.execute_query = AsyncMock(return_value=[{"id": "p1"}])
    for collection in ("records", *connector_delete._NAME_PEOPLE, "apps"):
        for link in PEOPLE_LINKS:
            assert await Neo4jProvider._people_of(neo4j, collection, ["n1"], link, "") == ["p1"]
            call = neo4j.client.execute_query.await_args
            types = call.args[0].split("[r:")[1].split("]")[0].split("|")
            assert f"(n:{collection_to_label(collection)} " in call.args[0] and f"(p:{collection_to_label('person')})" in call.args[0]
            assert call.kwargs["parameters"]["type"] == edge_collection_to_relationship(link.collection) in types
