"""The labels (categories, topics, languages), and the people, that only a deleted connector's records linked, on PostgreSQL against a real database. They go in short transactions of their own
before the connector does. Whoever links a label holds it until the commit, so a label that is being linked meanwhile stays; whoever comes too late is told that it is gone.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import pytest

import app.services.graph_db.postgres.delete as delete_module
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.db import LockTimeout
from app.exceptions.graph_db_exceptions import TaxonomyNodeGoneError
from app.models.blocks import SemanticMetadata
from app.models.entities import Person
from app.modules.entity_resolution.models import (
    TOPIC,
    EntityResolution,
    ResolutionMode,
    ResolvedEntity,
)
from app.modules.transformers.graphdb import GraphDBTransformer
from tests.support.eventually import until
from tests.support.log_capture import failure_line

from .test_access import w as w

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.db import Tx

    from .test_access import World

pytestmark = pytest.mark.integration
RECORDS = 6      # of the connector that is deleted
STORE_TEXT = "canceling statement due to lock timeout, topic 0"


async def two_connectors(w: World, topics: int = 1) -> None:
    """``c1``, whose records alone link the topics ``t0``, ``t1``, ..., and ``c2`` with the record ``new``, which links the topic ``mine``."""
    await w.nodes("apps", {"_key": "c1", "type": "DRIVE"}, {"_key": "c2", "type": "DRIVE"})
    await w.nodes("records", *({"_key": f"old{r}", "connectorId": "c1", "virtualRecordId": f"v{r}"} for r in range(RECORDS)), {"_key": "new", "connectorId": "c2", "virtualRecordId": "vn"})
    await w.nodes("topics", {"_key": "mine", "name": "mine"}, *({"_key": f"t{i}", "name": f"topic {i}", "normalizedName": f"topic {i}"} for i in range(topics)))
    await w.edge("belongsToTopic", ("records", "new"), ("topics", "mine"))
    for i in range(topics):
        for r in range(RECORDS):
            await w.edge("belongsToTopic", ("records", f"old{r}"), ("topics", f"t{i}"))


async def linked(w: World, record: str) -> dict[str, bool]:
    """The topics the record links, and whether each is there."""
    rows = await w.p._q(lambda tx: tx.fetch("""SELECT e.to_id AS id, n.id IS NOT NULL AS there FROM graph.edges e
        LEFT JOIN graph.nodes n ON n.org_id = e.org_id AND n.coll = e.to_coll AND n.id = e.to_id WHERE e.org_id = $1 AND e.coll = 'belongsToTopic' AND e.from_id = $2""", w.org, record), None)
    return {r["id"]: r["there"] for r in rows}


async def topics_left(w: World) -> set[str]:
    rows = await w.p._q(lambda tx: tx.fetch("SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'topics'", w.org), None)
    return {r["id"] for r in rows}


async def _links(w: World, transaction: str) -> None:
    await w.p.batch_create_edges([{"from_collection": "records", "from_id": "new", "to_collection": "topics", "to_id": "t0"}], "belongsToTopic", transaction=transaction)


async def _copies(w: World, transaction: str) -> None:
    assert await w.p.copy_document_relationships("old0", "new", transaction)


async def _moves(w: World, transaction: str) -> None:
    assert await w.p.move_taxonomy_edges("topics", "mine", "t0", w.org, set_merged_from="mine", transaction=transaction) == 1


@pytest.mark.parametrize("write", [_links, _copies, _moves])
async def test_a_label_that_a_record_is_being_linked_to_stays(w: World, write: Callable[[World, str], Awaitable[None]]) -> None:
    await two_connectors(w)
    writer = await w.p.begin_transaction([], [])
    await write(w, writer)
    got = await w.p.delete_connector_instance("c1", w.org)      # it cannot see the link yet
    await w.p.commit_transaction(writer)
    assert got["success"] is True and got["deleted_orphan_taxonomy_count"] == 0
    assert (await linked(w, "new"))["t0"] is True


async def test_a_link_to_a_label_that_is_being_removed_waits_and_then_is_refused(w: World) -> None:
    await two_connectors(w)
    await w.p._q(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1 AND from_id LIKE 'old%'", w.org), None, write=True)
    delete = await w.p.begin_transaction([], [])
    assert await w.p._q(lambda tx: delete_module._remove_unlinked_labels(tx, w.org, "topics", ["t0"]), delete) == 1
    pid = await w.p._q(lambda tx: tx.fetchval("SELECT pg_backend_pid()"), delete)
    link = asyncio.create_task(w.p.batch_create_edges([{"from_collection": "records", "from_id": "new", "to_collection": "topics", "to_id": t} for t in ("t0", "mine")], "belongsToTopic"))
    waits = await until(lambda: w.p._q(lambda tx: tx.fetchval("SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE NOT l.granted AND $1 = ANY(pg_blocking_pids(l.pid)))", pid), None), timeout=4)
    await w.p.commit_transaction(delete)
    with pytest.raises(TaxonomyNodeGoneError):
        await link
    assert waits and await linked(w, "new") == {"mine": True}


async def test_a_record_that_is_indexed_while_its_label_goes_gets_the_label_again(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The indexing step has resolved the record's topic to a node that is there; the connector that alone used it is deleted before the record is linked."""
    await two_connectors(w)
    step = GraphDBTransformer(w.p, logging.getLogger("label-test"))
    real = step.graph_data_store.execute_idempotent_in_transaction
    deletes: list[dict] = []

    async def deleted_first(*args: Any, **kwargs: Any) -> Any:      # noqa: ANN401
        if not deletes:
            deletes.append(await w.p.delete_connector_instance("c1", w.org))
        return await real(*args, **kwargs)
    monkeypatch.setattr(step.graph_data_store, "execute_idempotent_in_transaction", deleted_first)
    resolution = EntityResolution(org_id=w.org, mode=ResolutionMode.APPLY)
    topic = ResolvedEntity(kind=TOPIC, key="t0", name="topic 0", normalized="topic 0", is_new=False, decision="matched", extracted_names=["topic 0"])
    resolution.add(topic)
    resolution.by_extracted[(TOPIC.collection, "topic 0")] = topic
    await step.save_metadata_to_db("new", SemanticMetadata(topics=["topic 0"], categories=[], languages=[], departments=[]), "vn", resolution=resolution)
    assert deletes[0]["deleted_orphan_taxonomy_count"] == 1
    assert await linked(w, "new") == {"t0": True}


async def test_the_labels_go_a_few_at_a_time_each_once_in_transactions_of_their_own(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await two_connectors(w, topics=5)
    monkeypatch.setattr(delete_module, "_CHUNK", 5)      # two batches of records, each linking every label
    monkeypatch.setattr(delete_module, "_LABELS", 2, raising=False)
    real_labels, real_finish = delete_module._remove_unlinked_labels, delete_module._finish_connector
    steps: list[tuple[str, list[str]]] = []

    async def xid(tx: Tx) -> str:
        return await tx.fetchval("SELECT pg_current_xact_id()::text")

    async def labels(tx: Tx, org: str, coll: str, keys: list[str]) -> int:
        steps.append((await xid(tx), sorted(keys)))
        return await real_labels(tx, org, coll, keys)

    async def finish(tx: Tx, *args: Any) -> Any:      # noqa: ANN401
        steps.append((await xid(tx), []))
        return await real_finish(tx, *args)
    monkeypatch.setattr(delete_module, "_remove_unlinked_labels", labels)
    monkeypatch.setattr(delete_module, "_finish_connector", finish)
    got = await w.p.delete_connector_instance("c1", w.org)
    assert got["success"] is True and got["deleted_orphan_taxonomy_count"] == 5 and await topics_left(w) == {"mine"}
    assert [keys for _, keys in steps] == [["t0", "t1"], ["t2", "t3"], ["t4"], []]
    assert len({x for x, _ in steps}) == 4


async def test_a_step_that_fails_once_leaves_no_label_behind(w: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    await two_connectors(w, topics=5)
    monkeypatch.setattr(delete_module, "_LABELS", 2, raising=False)
    real = delete_module._remove_unlinked_labels
    tries: list[list[str]] = []

    async def fails_once(tx: Tx, org: str, coll: str, keys: list[str]) -> int:
        tries.append(sorted(keys))
        if len(tries) == 1:
            raise RuntimeError(STORE_TEXT)
        return await real(tx, org, coll, keys)
    monkeypatch.setattr(delete_module, "_remove_unlinked_labels", fails_once)
    got = await w.p.delete_connector_instance("c1", w.org)
    assert got["success"] is True and got["deleted_orphan_taxonomy_count"] == 5 and await topics_left(w) == {"mine"}
    assert tries == [["t0", "t1"], ["t2", "t3"], ["t4"], ["t0", "t1"]]
    assert not [r for r in caplog.records if r.getMessage() == "graph.provider.step_failed"]


async def test_labels_that_cannot_be_removed_stay_and_the_connector_goes(w: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    await two_connectors(w, topics=5)
    monkeypatch.setattr(delete_module, "_LABELS", 1, raising=False)
    tries: list[list[str]] = []

    async def fails(tx: Tx, org: str, coll: str, keys: list[str]) -> int:
        tries.append(keys)
        raise RuntimeError(STORE_TEXT)
    monkeypatch.setattr(delete_module, "_remove_unlinked_labels", fails)
    with caplog.at_level(logging.INFO):
        got = await w.p.delete_connector_instance("c1", w.org)
    assert got["success"] is True and got["deleted_records_count"] == RECORDS and got["deleted_orphan_taxonomy_count"] == 0
    assert len(tries) == delete_module._LABEL_FAILURES and await topics_left(w) == {"mine", *(f"t{i}" for i in range(5))}
    assert (await w.p.delete_connector_instance("c1", w.org))["error"] == "Connector instance c1 not found"
    line = failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.ERROR, STORE_TEXT)
    assert line["step"] == "unlinked_labels" and line["connector_id"] == "c1"


@pytest.mark.parametrize("first_one", ["commits", "stops"])
async def test_a_delete_does_not_finish_past_a_label_that_another_run_of_it_is_removing(w: World, monkeypatch: pytest.MonkeyPatch, first_one: str) -> None:
    """The first run has removed the label and not committed when the second one gets there. Whichever of them answers counts the label, and it is gone, also when the first
    run stops there: its transaction is rolled back, and nothing else would remove the label once the connector and its stash are gone."""
    await two_connectors(w)
    real = delete_module._remove_unlinked_labels
    held, go_on, pids = asyncio.Event(), asyncio.Event(), []

    async def holds(tx: Tx, org: str, coll: str, keys: list[str]) -> int:
        removed = await real(tx, org, coll, keys)
        if not pids:
            pids.append(await tx.fetchval("SELECT pg_backend_pid()"))
            held.set()
            await go_on.wait()
        return removed
    monkeypatch.setattr(delete_module, "_remove_unlinked_labels", holds)
    first = asyncio.create_task(w.p.delete_connector_instance("c1", w.org))
    await held.wait()
    second = asyncio.create_task(w.p.delete_connector_instance("c1", w.org))

    async def there() -> bool:
        return second.done() or await w.p._q(lambda tx: tx.fetchval("SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE NOT l.granted AND $1 = ANY(pg_blocking_pids(l.pid)))", pids[0]), None)
    reached = await until(there, timeout=4)
    if first_one == "stops":
        first.cancel()
    else:
        go_on.set()
    got = await asyncio.gather(first, second, return_exceptions=True)
    assert reached and isinstance(got[0], asyncio.CancelledError) is (first_one == "stops"), got
    won = [g for g in got if isinstance(g, dict) and g["success"]]
    assert len(won) == 1 and (won[0]["deleted_orphan_taxonomy_count"], await topics_left(w)) == (1, {"mine"}), got


async def test_labels_nobody_could_look_at_are_kept_for_the_call_that_finishes_the_delete(w: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Another run holds the stash row through every try of the label step and lets it go before the last unit."""
    await two_connectors(w, topics=5)
    monkeypatch.setattr(delete_module, "_LABELS", 1)
    real, tries = delete_module._label_batch, []

    async def batch(tx: Tx, *args: Any) -> None:      # noqa: ANN401
        async def execute(*_: Any) -> None:      # noqa: ANN401
            tries.append(args)
            raise LockTimeout(STORE_TEXT)
        monkeypatch.setattr(tx, "execute", execute)
        await real(tx, *args)
    monkeypatch.setattr(delete_module, "_label_batch", batch)
    got = await w.p.delete_connector_instance("c1", w.org)
    assert got["success"] is False and got["partial"] is True and STORE_TEXT not in got["error"]
    line = failure_line(caplog.records, "graph.provider.failed", "timeout", logging.WARNING, STORE_TEXT)
    assert line["op"] == "delete_connector_instance" and line["connector_id"] == "c1" and line["partial"] is True
    assert len(tries) == delete_module._LABEL_FAILURES and len(await topics_left(w)) == 6

    monkeypatch.setattr(delete_module, "_label_batch", real)
    got = await w.p.delete_connector_instance("c1", w.org)
    assert got["success"] is True and got["deleted_orphan_taxonomy_count"] == 5 and await topics_left(w) == {"mine"}


async def test_held_labels_that_a_later_try_got_past_do_not_keep_the_delete_open(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``t0`` meets the held stash row once and goes on its second try; ``t1`` cannot be removed at all, which does not keep the connector."""
    await two_connectors(w, topics=2)
    monkeypatch.setattr(delete_module, "_LABELS", 1)
    real, tries = delete_module._label_batch, []

    async def batch(tx: Tx, org: str, coll: str, keys: list[str], stash_id: str) -> None:
        tries.append(keys[0])
        if keys == ["t1"]:
            raise RuntimeError(STORE_TEXT)
        if tries.count("t0") == 1:
            raise delete_module._LabelsHeldError("held")
        await real(tx, org, coll, keys, stash_id)
    monkeypatch.setattr(delete_module, "_label_batch", batch)
    got = await w.p.delete_connector_instance("c1", w.org)
    assert tries == ["t0", "t1", "t0", "t1"]
    assert got["success"] is True and got["deleted_orphan_taxonomy_count"] == 1 and await topics_left(w) == {"mine", "t1"}


async def test_nodes_a_build_adds_that_describe_only_the_connectors_records_go_with_it(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``extra_record_describing_nodes``: the links run from such a node to the records it describes. Teams stand in for one here."""
    await two_connectors(w)
    monkeypatch.setattr(delete_module, "extra_record_describing_nodes", lambda: {"teams": (("permission",), "deleted_teams_count")}, raising=False)
    await w.nodes("teams", {"_key": "of-c1"}, {"_key": "of-both"})
    for team, record in (("of-c1", "old0"), ("of-c1", "old1"), ("of-both", "old0"), ("of-both", "new")):
        await w.edge("permission", ("teams", team), ("records", record), type="TEAM", role="READER")
    got = await w.p.delete_connector_instance("c1", w.org)
    left = await w.p._q(lambda tx: tx.fetch("SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'teams'", w.org), None)
    assert got["success"] is True and [r["id"] for r in left] == ["of-both"]
    assert got["deleted_teams_count"] == 1 and got["deleted_orphan_taxonomy_count"] == 1


async def _with_people(w: World) -> None:
    """``c1`` alone names an author, a guest with access to the app and one member each of a group and a role; ``c2`` names ``known`` too; ``pen`` belongs to a custom source."""
    await two_connectors(w)
    await w.nodes("groups", {"_key": "g1", "connectorId": "c1"})
    await w.nodes("roles", {"_key": "ro1", "connectorId": "c1"})
    await w.nodes("recordGroups", {"_key": "rg1", "connectorId": "c1"})
    await w.nodes("users", {"_key": "user"})
    await w.nodes("person", *({"_key": p, "email": f"{p}@example.test"} for p in ("author", "guest", "member", "actor", "reader", "known", "unrelated")),
                  {"_key": "pen", "email": "pen@example.test", "pushAddress": "pen"})
    for record, people in (("old0", ("author", "known", "pen")), ("new", ("known",))):
        for person in people:
            await w.edge("entityRelations", ("records", record), ("person", person), edgeType="AUTHORED_BY")
    await w.edge("entityRelations", ("records", "old0"), ("users", "user"), edgeType="CREATED_BY")
    for person, node in (("guest", ("records", "old1")), ("member", ("groups", "g1")), ("actor", ("roles", "ro1")), ("reader", ("recordGroups", "rg1"))):
        await w.edge("permission", ("person", person), node, type="USER", role="READER")
    await w.edge("userAppRelation", ("person", "guest"), ("apps", "c1"), isExternalUser=True)


async def _people_left(w: World) -> set[str]:
    rows = await w.p._q(lambda tx: tx.fetch("SELECT id FROM graph.nodes WHERE org_id = $1 AND coll IN ('person', 'users')", w.org), None)
    return {r["id"] for r in rows}


KEPT_PEOPLE = {"known", "unrelated", "pen", "user", "u", "other"}      # ``u`` and ``other``: the world's own users


async def test_the_people_only_the_connector_named_go_with_it_and_nobody_else(w: World) -> None:
    await _with_people(w)
    got = await w.p.delete_connector_instance("c1", w.org)
    assert got["success"] is True and got["deleted_orphan_taxonomy_count"] == 1
    assert await _people_left(w) == KEPT_PEOPLE


async def test_people_a_stopped_delete_left_go_with_the_next_call(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await _with_people(w)
    with monkeypatch.context() as m:
        async def stops(*_: Any) -> None:      # noqa: ANN401
            raise RuntimeError(STORE_TEXT)
        m.setattr(delete_module, "_remove_stashed_labels", stops)
        assert (await w.p.delete_connector_instance("c1", w.org))["partial"] is True
    assert "author" in await _people_left(w)
    assert (await w.p.delete_connector_instance("c1", w.org))["success"] is True
    assert await _people_left(w) == KEPT_PEOPLE


@pytest.mark.parametrize("link", ["grant", "relation"])
async def test_a_person_who_is_being_linked_stays(w: World, link: str) -> None:
    """The writer of a grant holds the person by the email until it commits, the writer of a relation by the row: the delete waits and then sees the link."""
    await _with_people(w)
    writer = await w.p.begin_transaction([], [])
    if link == "relation":
        relation = {"from_collection": "records", "from_id": "new", "to_collection": "person", "to_id": "author", "edgeType": "AUTHORED_BY"}
        await w.p.replace_record_entity_relations("new", ["person"], "SOURCE", [relation], transaction=writer)
    else:
        assert await w.p.upsert_person_by_email(Person(email="author@example.test", org_id=w.org), transaction=writer) == "author"
        await w.p.batch_create_edges([{"from_collection": "person", "from_id": "author", "to_collection": "records", "to_id": "new", "type": "USER", "role": "READER"}], "permission", transaction=writer)
    pid = await w.p._q(lambda tx: tx.fetchval("SELECT pg_backend_pid()"), writer)
    deleting = asyncio.create_task(w.p.delete_connector_instance("c1", w.org))
    assert await until(lambda: w.p._q(lambda tx: tx.fetchval("SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE NOT l.granted AND $1 = ANY(pg_blocking_pids(l.pid)))", pid), None), timeout=4)
    await w.p.commit_transaction(writer)
    assert (await deleting)["success"] is True
    assert await _people_left(w) == KEPT_PEOPLE | {"author"}


async def test_people_of_nodes_with_more_links_than_one_transaction_takes_go_too(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(delete_module, "_EDGES", 2)
    await _with_people(w)
    for i in range(7):
        await w.nodes("person", {"_key": f"many{i}", "email": f"many{i}@example.test"})
        for node in (("groups", "g1"), ("recordGroups", "rg1"), ("records", "old1")):
            await w.edge("permission", ("person", f"many{i}"), node, type="USER", role="READER")
    assert (await w.p.delete_connector_instance("c1", w.org))["success"] is True
    assert await _people_left(w) == KEPT_PEOPLE


async def test_a_person_removed_between_the_look_up_and_the_link_is_made_again(w: World) -> None:
    await _with_people(w)
    looked_up: list[str] = []

    async def save(tx: Any) -> None:      # noqa: ANN401
        found = await w.p.get_person_by_email("author@example.test", w.org, tx.txn)
        looked_up.append(found.id if found else await tx.upsert_person_by_email(Person(email="author@example.test", org_id=w.org), raise_on_error=True))
        if len(looked_up) == 1:
            assert (await w.p.delete_connector_instance("c1", w.org))["success"] is True
        edge = {"from_collection": "records", "from_id": "new", "to_collection": "person", "to_id": looked_up[-1], "edgeType": "OWNED_BY"}
        await tx.replace_record_entity_relations("new", ["person"], "INFERRED", [edge])
    await GraphDataStore(logging.getLogger("t"), w.p).execute_in_transaction(save, explicit=True)

    assert looked_up[0] == "author" != looked_up[1]
    edges = await w.p._q(lambda tx: tx.fetch("SELECT to_id FROM graph.edges WHERE org_id = $1 AND coll = 'entityRelations' AND from_id = 'new' AND to_coll = 'person'", w.org), None)
    assert looked_up[1] in {e["to_id"] for e in edges} <= await _people_left(w)
