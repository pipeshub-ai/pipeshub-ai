"""Claim writes on a real Neo4j, ArangoDB and PostgreSQL.

- Every write of a record sets ``attrRev`` one past the stored value and ``changedAt`` from the store's clock, in the
  statement that writes, whichever provider method writes it; a payload that carries an old ``attrRev`` cannot wind it
  back. A write of the record's type row bumps the record too.
- ``compare_and_set_nodes`` applies only on the value read, and ``write_claims`` loses no update when writers race on
  one record, nor when the connector's upsert races a claim writer (the upsert never writes a claim map).

The bump is behind the release switch ``attr_rev.ATTR_REV_WRITE``; these tests turn it on as the release that writes the
fields will: the switch for Neo4j and PostgreSQL (the kernel sets ``pipeshub.attr_rev_write`` in every unit from it), the
computed values for ArangoDB.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import re
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.models.entities import RecordType, TicketRecord
from app.modules.attributes import claims
from app.modules.attributes.claims import (
    ClaimWriteConflict,
    ClaimWriteOutcome,
    decode_map,
    encode_map,
    write_claims,
)
from app.services.graph_db import attr_rev
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.unit.services.graph_db.attr_rev_writers import NODE_WRITERS, RECORD_WRITERS

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("claim-writes-it")

RECORDS = CollectionNames.RECORDS.value
TICKETS = CollectionNames.TICKETS.value
ARANGO_DB = "claim_writes_it"
WRITERS = 6
TRIALS = 5
SEED = int(os.environ.get("CLAIM_WRITES_IT_SEED") or random.SystemRandom().randrange(1 << 30))


@contextlib.asynccontextmanager
async def _postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, str]]:
    url = os.environ.get("PG_CORE_URL")
    if not url:
        pytest.skip("PG_CORE_URL is not set")
    from app.core.db import DbConfig, KernelDB
    from app.core.org_context import OrgContext, bind
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    org = uuid.uuid4().hex[:24]
    try:
        with bind(OrgContext(org, None, "job", "job:test", "t")):
            try:
                yield PostgresGraphProvider(logger, db), org
            finally:
                await db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
                await db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
    finally:
        await db.close()


@contextlib.asynccontextmanager
async def store_with_claims(backend: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, str]]:
    """A provider of ``backend`` with attrRev written, and a fresh org whose records are removed afterwards."""
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    if backend == "postgres":
        async with _postgres(monkeypatch) as (provider, org):
            yield provider, org
        return
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (connect_neo4j(logger, monkeypatch) if backend == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(backend, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        if backend == "arango":
            await provider.http_client.ensure_computed_values(RECORDS, attr_rev.ATTR_REV_COMPUTED_VALUES)
        org = f"cw{uuid.uuid4().hex[:10]}"
        try:
            yield provider, org
        finally:
            if isinstance(provider, Neo4jProvider):
                await provider.client.execute_query(
                    "MATCH (n) WHERE (n:Record OR n:Ticket) AND n.orgId = $org DETACH DELETE n", parameters={"org": org},
                )
            else:
                keys = [d["_key"] for d in await provider.get_nodes_by_filters(RECORDS, {"orgId": org})]
                if keys:
                    await provider.delete_nodes_and_edges(keys, RECORDS)
                    await provider.http_client.execute_aql(
                        f"FOR k IN @keys REMOVE k IN {TICKETS} OPTIONS {{ ignoreErrors: true }}", {"keys": keys},
                    )


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, str]]:
    async with store_with_claims(request.param, monkeypatch) as store:
        yield store


def _ticket(org: str, key: str, *, name: str = "Issue", priority: str = "HIGH") -> TicketRecord:
    return TicketRecord(
        id=key, org_id=org, record_name=name, external_record_id=f"ext-{key}", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=f"conn-{org}",
        record_type=RecordType.TICKET, indexing_status="COMPLETED", priority=priority,
    )


async def _record(provider: object, key: str) -> dict:
    node = await provider.get_document(key, RECORDS)
    assert node is not None
    return node


async def _new_record(provider: object, org: str) -> str:
    key = str(uuid.uuid4())
    await provider.batch_upsert_records([_ticket(org, key)])
    return key


async def test_a_new_record_carries_an_attr_rev_and_the_store_clock(graph) -> None:
    provider, org = graph
    before = await provider.store_time()
    key = await _new_record(provider, org)
    after = await provider.store_time()
    node = await _record(provider, key)
    assert node["attrRev"] >= 1
    assert before * 1000 - 5 <= node["changedAt"] <= after * 1000 + 5


# One write per writer of ``attr_rev_writers.NODE_WRITERS``, of ``coll`` (records or a type collection) for the record ``key``:
# the record's ``recordName``, or the type row's ``priority``. Each must apply; the test then reads the record's counter.
_FIELD = {RECORDS: ("recordName", "Issue", "Renamed"), TICKETS: ("priority", "HIGH", "LOW")}


def _replacement(doc: dict, field: str, value: object) -> dict:
    return {k: v for k, v in doc.items() if k not in attr_rev.RECORD_FIELDS_A_REPLACE_KEEPS and k != "_id"} | {field: value}


async def _absent(p: object, coll: str, key: str) -> dict:
    """The node's document, removed so a create-if-absent creates it again (a type row: its record stays)."""
    doc = await p.get_document(key, coll)
    if coll == RECORDS:
        # PostgreSQL refuses a delete_nodes of a record (its type row would stay)
        await p.delete_nodes_and_edges([key], coll)
    else:
        assert await p.delete_nodes([key], coll)
    assert await p.get_document(key, coll) is None
    return {k: v for k, v in doc.items() if k not in attr_rev.RECORD_FIELDS_A_REPLACE_KEEPS and k not in ("_id", "_rev")}


async def _node_write(p: object, coll: str, key: str, writer: str) -> None:
    from app.services.graph_db.conditions import NOT_NULL, Cond

    field, old, new = _FIELD[coll]
    upd = {field: new}
    if writer == "batch_upsert_nodes":
        assert await p.batch_upsert_nodes([{**(await p.get_document(key, coll)), **upd, "id": key}], collection=coll)
    elif writer == "update_node":
        assert await p.update_node(key, coll, upd)
    elif writer == "batch_update_nodes":
        assert await p.batch_update_nodes([{"id": key, **upd}], coll)
    elif writer == "update_node_fields_if":
        assert await p.update_node_fields_if(key, coll, upd, [Cond(field, NOT_NULL)])
    elif writer == "update_nodes_if":
        assert await p.update_nodes_if(coll, {key: upd}, [Cond(field, NOT_NULL)]) == [key]
    elif writer == "compare_and_set_nodes":
        assert await p.compare_and_set_nodes(coll, field, [(key, upd, old)]) == [key]
    elif writer == "update_node_fields_if_match":
        assert await p.update_node_fields_if_match(key, coll, upd, {field: old})
    elif writer == "update_nodes_fields_if_match":
        assert await p.update_nodes_fields_if_match(coll, [(key, upd, {field: old})]) == [key]
    elif writer == "update_node_if_unchanged":
        doc = await p.get_document(key, coll)
        assert await p.update_node_if_unchanged(key, coll, upd, doc, {field: old})
    elif writer == "update_node_if_match":
        doc = await p.get_document(key, coll)
        assert await p.update_node_if_match(key, coll, _replacement(doc, field, new), field, old)
    elif writer == "increment_node_field":
        assert await p.increment_node_field(key, coll, "version" if coll == RECORDS else "storyPoints") is not None
    elif writer in ("create_node_if_absent", "ensure_nodes"):
        doc = {**(await _absent(p, coll, key)), **upd}
        if writer == "create_node_if_absent":
            assert await p.create_node_if_absent(key, coll, doc)
        else:
            await p.ensure_nodes([{**doc, "_key": key}], coll)
    else:
        raise AssertionError(f"no recipe for {writer}")


# One write per writer of ``attr_rev_writers.RECORD_WRITERS`` of the record ``key``.
async def _record_write(p: object, org: str, key: str, writer: str) -> None:
    from app.services.graph_db.conditions import NOT_NULL, Cond

    if writer == "batch_upsert_records":
        await p.batch_upsert_records([_ticket(org, key, name="Renamed")])
    elif writer == "set_record_properties":
        assert await p.set_record_properties(key, values={"color": "red"}, previous_names=[], controls={},
                                             conditions=[Cond("recordName", NOT_NULL)])
    elif writer == "update_record_fields_for_ids":
        assert await p.update_record_fields_for_ids([key], {"recordName": "Renamed"}) == 1
    elif writer == "update_indexing_status_for_record_ids":
        await p.update_indexing_status_for_record_ids([key], "QUEUED")
    elif writer == "compare_and_set_indexing_status":
        assert await p.compare_and_set_indexing_status([key], "COMPLETED", "QUEUED") == [key]
    elif writer == "reset_indexing_status_for_connector":
        await p.reset_indexing_status_for_connector(f"conn-{org}", "QUEUED")
    elif writer == "soft_delete_records":
        from app.config.constants.arangodb import DeleteSource

        await p.soft_delete_records([key], f"conn-{org}", delete_source=DeleteSource.CONNECTOR.value,
                                    batch_id=str(uuid.uuid4()), deleted_by_user_id=None)
    else:
        raise AssertionError(f"no recipe for {writer}")


def test_every_classified_writer_has_a_recipe_here() -> None:
    import inspect

    source = inspect.getsource(_node_write) + inspect.getsource(_record_write)
    named = set(re.findall(r'"(\w+)"', source))
    assert sorted(NODE_WRITERS - named) == []
    assert sorted(RECORD_WRITERS - named) == []


@pytest.mark.parametrize("writer", sorted(RECORD_WRITERS))
async def test_every_record_writer_bumps_attr_rev_in_the_statement(graph, writer: str) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    stored = await _record(provider, key)
    await _record_write(provider, org, key, writer)
    node = await _record(provider, key)
    assert node["attrRev"] > stored["attrRev"]
    assert node["changedAt"] >= stored["changedAt"]


@pytest.mark.parametrize("coll", [RECORDS, TICKETS])
@pytest.mark.parametrize("writer", sorted(NODE_WRITERS))
async def test_every_node_writer_bumps_the_record_of_the_row_it_writes(graph, writer: str, coll: str) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    stored = await _record(provider, key)
    await _node_write(provider, coll, key, writer)
    if writer != "increment_node_field":
        field, _, new = _FIELD[coll]
        assert (await provider.get_document(key, coll))[field] == new
    node = await _record(provider, key)
    if coll == RECORDS and writer in ("create_node_if_absent", "ensure_nodes"):
        # a record created anew counts from the start
        assert node["attrRev"] >= 1
    else:
        assert node["attrRev"] > stored["attrRev"]
    assert node["changedAt"] >= stored["changedAt"]


async def test_a_payload_with_an_old_attr_rev_does_not_wind_the_counter_back(graph) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    for _ in range(3):
        await provider.update_node(key, RECORDS, {"recordName": "again"})
    rev = (await _record(provider, key))["attrRev"]
    await provider.update_node(key, RECORDS, {"recordName": "back", "attrRev": 1, "changedAt": 1})
    node = await _record(provider, key)
    assert node["attrRev"] == rev + 1
    assert node["changedAt"] > 1


async def test_a_record_whose_type_row_is_refused_is_not_written_either(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    before = await _record(provider, key)
    real = TicketRecord.to_arango_record
    monkeypatch.setattr(TicketRecord, "to_arango_record", lambda self: {**real(self), "storyPoints": "not a number"})
    # each store refuses the type row with its own error type
    with pytest.raises(Exception):  # noqa: B017
        await provider.batch_upsert_records([_ticket(org, key, name="Renamed")])
    after = await _record(provider, key)
    assert after["recordName"] == before["recordName"]
    assert after["attrRev"] == before["attrRev"]


async def test_compare_and_set_applies_only_on_the_value_read(graph) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    rev = (await _record(provider, key))["attrRev"]
    assert await provider.compare_and_set_nodes(RECORDS, "attrRev", [(key, {"sourceVersion": 5}, rev)]) == [key]
    # a writer that read the same revision is refused: the first write moved it
    assert await provider.compare_and_set_nodes(RECORDS, "attrRev", [(key, {"sourceVersion": 6}, rev)]) == []
    assert (await _record(provider, key))["sourceVersion"] == 5
    with pytest.raises(ValueError):
        await provider.compare_and_set_nodes(RECORDS, "attrRev", [(key, {"attrRev": 99}, rev + 1)])


async def test_compare_and_set_on_an_absent_field_and_a_missing_node(graph) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    assert await provider.compare_and_set_nodes(RECORDS, "valuesAsOf", [(key, {"valuesAsOf": "{}"}, None)]) == [key]
    assert await provider.compare_and_set_nodes(RECORDS, "valuesAsOf", [(key, {"valuesAsOf": "{}"}, None)]) == []
    assert await provider.compare_and_set_nodes(RECORDS, "attrRev", [(str(uuid.uuid4()), {"valuesAsOf": "{}"}, None)]) == []


def _adding(name: str, value: object) -> Callable[[str, dict], dict]:
    def mutate(_key: str, node: dict) -> dict:
        attrs = decode_map(node, claims.SOURCE_ATTRIBUTES)
        attrs[name] = value
        return {claims.SOURCE_ATTRIBUTES: encode_map(attrs)}
    return mutate


async def _until_written(provider: object, key: str, mutate, writer: str) -> ClaimWriteOutcome:
    """As a job does: a write that gave up after its retries is run again later. Only a write is success: a read that did not
    find the record (``missing``) or a mutation that changed nothing (``unchanged``) would leave the claim out silently."""
    for _ in range(20):
        try:
            outcome = await write_claims(provider, RECORDS, [key], mutate, writer=writer)
        except ClaimWriteConflict:
            await asyncio.sleep(random.uniform(0.01, 0.05))
            continue
        assert outcome.written == [key], (writer, outcome)
        return outcome
    raise AssertionError("never written")


async def test_racing_claim_writers_lose_no_update(graph) -> None:
    provider, org = graph
    rng = random.Random(SEED)
    for trial in range(TRIALS):
        key = await _new_record(provider, org)
        names = [f"{org}/f{trial}_{i}" for i in range(WRITERS)]
        order = rng.sample(names, len(names))
        outcomes = await asyncio.gather(*(_until_written(provider, key, _adding(n, i), f"w{i}") for i, n in enumerate(order)))
        node = await _record(provider, key)
        attrs = decode_map(node, claims.SOURCE_ATTRIBUTES)
        assert sorted(attrs) == sorted(names), (SEED, trial, node.get("attrRev"), outcomes)


async def test_the_connector_upsert_racing_a_claim_writer_loses_neither(graph) -> None:
    provider, org = graph
    rng = random.Random(SEED)
    for trial in range(TRIALS):
        key = await _new_record(provider, org)
        upserts = [provider.batch_upsert_records([_ticket(org, key, name=f"name-{trial}-{i}")]) for i in range(3)]
        writes = [_until_written(provider, key, _adding(f"{org}/k{i}", i), f"w{i}") for i in range(3)]
        tasks = upserts + writes
        rng.shuffle(tasks)
        results = await asyncio.gather(*tasks)
        node = await _record(provider, key)
        outcomes = [r for r in results if isinstance(r, ClaimWriteOutcome)]
        assert sorted(decode_map(node, claims.SOURCE_ATTRIBUTES)) == sorted(f"{org}/k{i}" for i in range(3)), (
            SEED, trial, node.get("attrRev"), outcomes)
        assert node["recordName"].startswith(f"name-{trial}-")


async def test_a_read_to_compare_and_set_never_returns_half_of_a_write(graph) -> None:
    # Each write adds one claim and moves attrRev by one, so a whole node holds one claim per step past the first.
    # Neo4j's plain read takes no lock: one landing during a commit saw the new attrRev beside the old claims, and a
    # writer that merged into those claims passed the check on that attrRev and dropped the claim the commit added.
    provider, org = graph
    key = await _new_record(provider, org)
    base = (await _record(provider, key))["attrRev"]
    writing = True
    torn: list[tuple[int, int]] = []

    async def write(i: int) -> None:
        for j in range(20):
            await _until_written(provider, key, _adding(f"{org}/r{i}_{j}", j), f"w{i}")

    async def read() -> None:
        while writing:
            for node in await provider.get_nodes_to_compare_and_set(RECORDS, [key]):
                if len(decode_map(node, claims.SOURCE_ATTRIBUTES)) != node["attrRev"] - base:
                    torn.append((len(decode_map(node, claims.SOURCE_ATTRIBUTES)), node["attrRev"] - base))

    readers = [asyncio.create_task(read()) for _ in range(4)]
    try:
        await asyncio.gather(*(write(i) for i in range(4)))
    finally:
        writing = False
        await asyncio.gather(*readers)
    node = await _record(provider, key)
    assert (len(decode_map(node, claims.SOURCE_ATTRIBUTES)), node["attrRev"] - base) == (80, 80)
    assert torn == [], torn[:5]


async def _until_blocked_on_lock(provider: Neo4jProvider, marker: str, timeout_s: float = 30.0) -> None:
    """Return once a Neo4j transaction running a query that names ``marker`` reports it is blocked by another."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        rows = await provider.client.execute_query(
            "SHOW TRANSACTIONS YIELD currentQuery, status WHERE status STARTS WITH 'Blocked' AND currentQuery CONTAINS $marker "
            "RETURN count(*) AS blocked", parameters={"marker": marker})
        if rows and rows[0]["blocked"]:
            return
        assert asyncio.get_running_loop().time() < deadline, "the read never waited on the held record"
        await asyncio.sleep(0.05)


async def test_a_claim_writer_reading_while_another_write_holds_the_record_loses_neither(graph) -> None:
    # The read lands while a write of the record is open; whichever version it returns, it returns whole, and Neo4j's
    # waits for the open write (its plain read would run past it, and one landing during the commit reads half of it).
    provider, org = graph
    key = await _new_record(provider, org)
    before = await _record(provider, key)
    held = await provider.begin_transaction([], [RECORDS], explicit=True)
    try:
        assert await provider.update_node(
            key, RECORDS, {claims.SOURCE_ATTRIBUTES: encode_map({f"{org}/held": 1})}, transaction=held)
        read = asyncio.create_task(provider.get_nodes_to_compare_and_set(RECORDS, [key]))
        if isinstance(provider, Neo4jProvider):
            # Seen waiting on the held record's lock, not just slow to start: only then does the commit below meet it mid-read.
            # The claim writer's own read runs the same query, so it starts only after this: the probe cannot match its wait
            # while the read under test has not reached the lock yet.
            await _until_blocked_on_lock(provider, "matchLock")
            assert not read.done()
        writer = asyncio.create_task(_until_written(provider, key, _adding(f"{org}/after", 2), "w"))
        await asyncio.sleep(0)
    except BaseException:
        await provider.rollback_transaction(held)
        raise
    await provider.commit_transaction(held)
    (seen,) = await read
    # the claim writer may take the node before this read once the held write commits
    rev = before["attrRev"]
    whole = {(rev, ()), (rev + 1, (f"{org}/held",)), (rev + 2, tuple(sorted([f"{org}/after", f"{org}/held"])))}
    assert (seen["attrRev"], tuple(sorted(decode_map(seen, claims.SOURCE_ATTRIBUTES)))) in whole
    if isinstance(provider, Neo4jProvider):
        assert seen["attrRev"] > rev
    await writer
    node = await _record(provider, key)
    assert sorted(decode_map(node, claims.SOURCE_ATTRIBUTES)) == sorted([f"{org}/held", f"{org}/after"])


class _WriterLandsBetween:
    """The provider, with another writer's update landing between the claim writer's first read and its first write."""

    def __init__(self, provider: object, key: str) -> None:
        self._provider, self._key, self._landed = provider, key, False

    def __getattr__(self, name: str) -> object:
        return getattr(self._provider, name)

    async def compare_and_set_nodes(self, *args: object) -> list[str]:
        if not self._landed:
            self._landed = True
            await self._provider.update_node(self._key, RECORDS, {"recordName": "between"})
        return await self._provider.compare_and_set_nodes(*args)


async def test_a_claim_write_refused_once_is_computed_again_from_the_new_node(graph) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    seen: list[str] = []

    def mutate(_key: str, node: dict) -> dict:
        seen.append(node["recordName"])
        return {claims.SOURCE_ATTRIBUTES: json.dumps({"k": node["recordName"]})}

    outcome = await write_claims(_WriterLandsBetween(provider, key), RECORDS, [key], mutate, writer="test")
    node = await _record(provider, key)
    assert outcome.written == [key] and outcome.cas_retries == 1
    assert seen == ["Issue", "between"]
    assert decode_map(node, claims.SOURCE_ATTRIBUTES) == {"k": "between"}
    assert node["recordName"] == "between"


async def test_a_values_pass_chunk_merges_into_the_stored_claims(graph) -> None:
    from app.modules.attributes import values_pass as vp
    from app.modules.attributes.claims import (
        SOURCE_ATTRIBUTES,
        VALUES_AS_OF,
        decode_map,
    )

    provider, org = graph
    key = await _new_record(provider, org)
    first = await vp.write_chunk(provider, RECORDS, 1, ["a", "b"], [vp.ChunkRead(key, {"a": 1, "b": 2}, 5, 0)],
                                 connector_id=f"conn-{org}")
    second = await vp.write_chunk(provider, RECORDS, 2, ["c"], [vp.ChunkRead(key, {"c": 3}, 5, 0)], connector_id=f"conn-{org}")
    again = await vp.write_chunk(provider, RECORDS, 1, ["a", "b"], [vp.ChunkRead(key, {"a": 9}, 6, 0)],
                                 connector_id=f"conn-{org}")
    assert first.written == second.written == again.written == [key]
    node = await _record(provider, key)
    assert decode_map(node, SOURCE_ATTRIBUTES) == {"a": 9, "c": 3}
    assert decode_map(node, VALUES_AS_OF) == {"1": 6, "g1": 0, "2": 5, "g2": 0}


async def test_an_upsert_then_its_chunk_one_leaves_the_values_current_until_the_source_changes(
        graph, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.models import entities
    from app.modules.attributes import values_pass as vp

    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    provider, org = graph
    key = str(uuid.uuid4())
    ticket = _ticket(org, key)
    ticket.source_attributes, ticket.source_updated_at = {"a": 1}, 1_000
    await provider.batch_upsert_records([ticket])
    store = GraphDataStore(logger, provider)
    out = await store.write_claim_chunk(f"conn-{org}", 1, ["a"], [vp.ChunkRead(key, {"a": 1}, 1_000, 0)])
    assert out.written == [key]
    node = await _record(provider, key)
    assert node["sourceVersion"] == 1_000 and vp.chunk_is_current(node, 1)
    assert decode_map(node, claims.SOURCE_ATTRIBUTES) == {"a": 1}
    ticket.source_updated_at = 2_000
    await provider.batch_upsert_records([ticket])
    node = await _record(provider, key)
    assert not vp.chunk_is_current(node, 1), "values read before the source changed are unknown, never answered"
    assert decode_map(node, claims.SOURCE_ATTRIBUTES) == {"a": 1}, "the upsert never replaces the claim map"


async def test_the_background_values_pass_writes_chunk_two_beside_chunk_one(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    """After a sync wrote chunk 1, the values pass reads chunk 2 of the same records, page by page, finds each record by
    its source id, and writes chunk 2 at the version it was read at: chunk 1 is kept, both chunks are current, and the
    chunk's keys read ``indexed`` once the pass of a complete sync finished."""
    from app.connectors.core.attributes.values_passes import (
        PassBudget,
        run_values_passes,
    )
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.models import entities
    from app.modules.attributes import coverage as cov
    from app.modules.attributes import values_pass as vp
    from app.modules.attributes.definition import AttributeDefinition, AttributeType

    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    provider, org = graph
    connector_id = f"conn-{org}"
    tickets = [_ticket(org, str(uuid.uuid4())) for _ in range(3)]
    for t in tickets:
        t.source_attributes, t.source_updated_at = {f"{connector_id}/a": 1}, 1_000
    await provider.batch_upsert_records(tickets)
    store = GraphDataStore(logger, provider)
    await store.write_claim_chunk(connector_id, 1, [f"{connector_id}/a"],
                                  [vp.ChunkRead(t.id, {f"{connector_id}/a": 1}, 1_000, 0) for t in tickets])

    defs = [AttributeDefinition(key=f"{connector_id}/{f}", label=f, type=AttributeType.NUMBER, connector_name="JIRA",
                                connector_id=connector_id, values_chunk=chunk) for f, chunk in (("a", 1), ("c", 2))]
    saved: dict[str, object] = {}

    class _Config:
        async def get_config(self, key: str, *_: object, **__: object) -> object:
            return saved.get(key)

        async def compare_and_set_config(self, key: str, expected: object, value: object) -> bool:
            if saved.get(key) != expected:
                return False
            saved[key] = value
            return True

    config = _Config()
    await cov.CoverageStore(config).update(org, connector_id, lambda _: {defs[0].key: cov.INDEXED, defs[1].key: cov.BUILDING})
    external = [t.external_record_id for t in tickets]

    def fetcher(chunk: int, chunk_defs: list, budget: PassBudget) -> object:
        async def fetch(cursor: str | None) -> tuple[list, str | None]:
            start = int(cursor or 0)
            page = external[start:start + 2]
            budget.charge(1 + len(page))
            found = await provider.get_records_by_connector_external_ids(connector_id, page)
            reads = [vp.ChunkRead(found[e].id, {chunk_defs[0].key: n + start}, 1_000, 0) for n, e in enumerate(page)]
            return reads, str(start + 2) if start + 2 < len(external) else None
        return fetch

    out = await run_values_passes(store, config, org, connector_id, defs, fetcher, complete=True, log=logger)
    assert (out.finished, out.api_calls, out.promoted) == ([2], 2, 1)
    for n, t in enumerate(tickets):
        node = await _record(provider, t.id)
        assert decode_map(node, claims.SOURCE_ATTRIBUTES) == {f"{connector_id}/a": 1, f"{connector_id}/c": n}
        assert vp.chunk_is_current(node, 1) and vp.chunk_is_current(node, 2)
    assert await cov.CoverageStore(config).load(org, connector_id) == {defs[0].key: cov.INDEXED,
                                                                       defs[1].key: cov.INDEXED}


async def test_a_whole_record_replacement_keeps_the_counter_and_the_claims(graph) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    claimed = {claims.SOURCE_ATTRIBUTES: encode_map({"k": "v"}), "sourceVersion": 7, "valuesAsOf": encode_map({"1": 7})}
    for _ in range(2):
        await provider.update_node(key, RECORDS, {"recordName": "again"})
    rev = (await _record(provider, key))["attrRev"]
    assert await provider.compare_and_set_nodes(RECORDS, "attrRev", [(key, claimed, rev)]) == [key]
    before = await _record(provider, key)
    assert await provider.update_node_if_match(key, RECORDS, _replacement(before, "recordName", "Replaced"), "recordName", "again")
    node = await _record(provider, key)
    assert node["recordName"] == "Replaced"
    assert node["attrRev"] == before["attrRev"] + 1
    assert decode_map(node, claims.SOURCE_ATTRIBUTES) == {"k": "v"}
    assert node["sourceVersion"] == 7 and decode_map(node, "valuesAsOf") == {"1": 7}


@pytest.mark.parametrize("field", attr_rev.CLAIM_FIELDS)
async def test_a_record_replacement_that_carries_a_claim_is_refused(graph, field: str) -> None:
    provider, org = graph
    key = await _new_record(provider, org)
    before = await _record(provider, key)
    payload = {**_replacement(before, "recordName", "Replaced"), field: 1 if field == "sourceVersion" else encode_map({"k": 1})}
    with pytest.raises(ValueError, match="claim"):
        await provider.update_node_if_match(key, RECORDS, payload, "recordName", "Issue")
    assert (await _record(provider, key))["recordName"] == "Issue"


@pytest.mark.parametrize("caller_txn", [False, True], ids=["own", "caller"])
async def test_a_batch_upsert_of_typed_records_moves_each_counter_by_one(graph, caller_txn: bool) -> None:
    # the record and its type row written together are one change: a second bump for the type row was a wasted write per record
    provider, org = graph
    keys = [await _new_record(provider, org) for _ in range(3)]
    before = {k: (await _record(provider, k))["attrRev"] for k in keys}
    records = [_ticket(org, k, name="Renamed", priority="LOW") for k in keys]
    if caller_txn:
        txn = await provider.begin_transaction([], [RECORDS, TICKETS, CollectionNames.IS_OF_TYPE.value, CollectionNames.CODE_FILES.value,
                                                   CollectionNames.RECORD_GROUPS.value, "deletionLog"])
        await provider.batch_upsert_records(records, transaction=txn)
        await provider.commit_transaction(txn)
    else:
        await provider.batch_upsert_records(records)
    for k in keys:
        node = await _record(provider, k)
        assert (node["recordName"], node["attrRev"]) == ("Renamed", before[k] + 1), k
