"""What the record index reads from the graph and writes back to it, on a real Neo4j, ArangoDB and PostgreSQL.

- ``write_resolved_values`` moves neither ``attrRev`` nor ``changedAt``; it writes only at the record's ``attrRev`` (absent counts as
  0), never under a newer fence, skips a hash already stored, and never writes another connector's or org's record.
- ``get_records_changed_since`` pages a connector's records by ``(changedAt, _key)`` with no repeat and no miss, also across many
  records that share one ``changedAt``; ``get_connector_record_keys`` reads every record by key, those the store never stamped too.
- The deletion log reads 12,000 rows of one ``deletedAt`` in pages with no repeat and no miss.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import MissingOrgContext
from app.services.graph_db import attr_rev
from app.services.graph_db.arango.arango_http_provider import (
    EDGE_COLLECTIONS,
    NODE_COLLECTIONS,
)
from app.services.graph_db.attr_rev import ResolvedValuesRow
from tests.integration.graph_db.test_claim_writes_real_backends import (
    _ticket,
    store_with_claims,
)
from tests.integration.graph_db.test_deletion_log_real_backends import (
    _connector,
    _seed_rows,
)
from tests.integration.graph_db.test_resolved_values_real_backends import (
    _read_values as _stored_values,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

RECORDS = CollectionNames.RECORDS.value
VALUES = {"rv_kw": ["priority=high", "team=core"], "rv_nk": ["story_points"], "rv_nv": [5], "rv_dk": ["due"],
          "rv_dv": [1_766_000_000_000], "rv_unknown": ["severity"], "rv_draft": [], "rv_extracted": ["team"], "rv_corrected": []}


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str]]:
    async with store_with_claims(request.param, monkeypatch) as store:
        yield store


def _store(provider: Any) -> str:  # noqa: ANN401
    return {"Neo4jProvider": "neo4j", "ArangoHTTPProvider": "arango"}.get(type(provider).__name__, "postgres")


def _fence(epoch: int, rev: int) -> int:
    return (epoch << 32) | rev


def _row(org: str, key: str, rev: int, *, epoch: int = 1, rv_hash: str = "h1", values: dict | None = None,
         connector: str | None = None) -> ResolvedValuesRow:
    return ResolvedValuesRow(key=key, connector_id=connector or _connector(org), attr_rev=rev, fence=_fence(epoch, rev),
                             rv_hash=rv_hash, values=dict(VALUES if values is None else values))


async def _record(provider: Any, key: str) -> dict[str, Any]:  # noqa: ANN401
    node = await provider.get_document(key, RECORDS)
    assert node is not None
    return node


async def _new_records(provider: Any, org: str, n: int = 1) -> list[str]:  # noqa: ANN401
    keys = sorted(str(uuid.uuid4()) for _ in range(n))
    await provider.batch_upsert_records([_ticket(org, k) for k in keys])
    return keys


@contextlib.contextmanager
def _switch(monkeypatch: pytest.MonkeyPatch, on: bool) -> Iterator[None]:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", on)
    try:
        yield
    finally:
        monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)


@contextlib.asynccontextmanager
async def _unstamped(provider: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:  # noqa: ANN401
    """Writes inside set no ``attrRev`` and no ``changedAt``, as a release before the store set them: the switch off on Neo4j and
    PostgreSQL (the kernel sets the trigger's setting from it), and no computed values on ArangoDB's records."""
    arango = _store(provider) == "arango"
    if arango:
        await _set_computed_values(provider, [])
    try:
        with _switch(monkeypatch, False):
            yield
    finally:
        if arango:
            await _set_computed_values(provider, attr_rev.ATTR_REV_COMPUTED_VALUES)


async def _set_computed_values(provider: Any, wanted: list[dict[str, Any]]) -> None:  # noqa: ANN401
    client = provider.http_client
    session = await client._get_session()
    url = f"{client.base_url}/_db/{client.database}/_api/collection/{RECORDS}/properties"
    async with session.put(url, json={"computedValues": wanted}) as resp:
        assert resp.status == 200, resp.status


async def _stamp(provider: Any, org: str, keys: list[str], at: int, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """Give ``keys`` the ``changedAt`` ``at``, as one statement that writes many records at one store clock reading leaves them."""
    store = _store(provider)
    async with _unstamped(provider, monkeypatch):
        if store == "neo4j":
            await provider.client.execute_query("UNWIND $keys AS k MATCH (r:Record {id: k}) SET r.changedAt = $at",
                                                parameters={"keys": keys, "at": at})
        elif store == "arango":
            await provider.http_client.execute_aql(f"FOR k IN @keys UPDATE {{_key: k, changedAt: @at}} IN {RECORDS}",
                                                   {"keys": keys, "at": at})
        else:
            await provider._q(lambda tx: tx.execute(
                "UPDATE graph.nodes SET doc = jsonb_set(doc, '{changedAt}', to_jsonb($3::bigint)) "
                "WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])", org, keys, at), None, write=True)


async def _read_feed(provider: Any, org: str, since: int, limit: int) -> list[dict[str, Any]]:  # noqa: ANN401
    out: list[dict[str, Any]] = []
    after: tuple[int, str] | None = None
    for _ in range(1000):
        page = await provider.get_records_changed_since(org, _connector(org), since_ms=since, after=after, limit=limit)
        assert len(page) <= limit
        if not page:
            return out
        out.extend(page)
        after = (page[-1]["changedAt"], page[-1]["_key"])
    raise AssertionError("the feed never reached its end")


async def _read_keys(provider: Any, org: str, limit: int) -> list[dict[str, Any]]:  # noqa: ANN401
    out: list[dict[str, Any]] = []
    after: str | None = None
    for _ in range(1000):
        page = await provider.get_connector_record_keys(org, _connector(org), after_key=after, limit=limit)
        assert len(page) <= limit
        if not page:
            return out
        out.extend(page)
        after = page[-1]["_key"]
    raise AssertionError("the full pass never reached its end")


# ---- resolved values -------------------------------------------------------------------------------------------------------------


async def test_a_write_of_resolved_values_moves_neither_attr_rev_nor_changed_at(graph) -> None:
    provider, org = graph
    [key] = await _new_records(provider, org)
    before = await _record(provider, key)
    await asyncio.sleep(0.01)
    assert await provider.write_resolved_values(org, [_row(org, key, before["attrRev"])]) == [key]
    after = await _record(provider, key)
    assert (after["attrRev"], after["changedAt"]) == (before["attrRev"], before["changedAt"])
    held = (await provider.read_resolved_values(org, [key]))[key]
    assert held == {**VALUES, "rvFence": _fence(1, before["attrRev"]), "rvHash": "h1"}
    feed = await provider.get_records_changed_since(org, _connector(org), since_ms=before["changedAt"], after=None, limit=10)
    assert [r["_key"] for r in feed] == [key] and feed[0]["changedAt"] == before["changedAt"]


async def test_a_write_at_a_moved_attr_rev_is_refused(graph) -> None:
    provider, org = graph
    [key] = await _new_records(provider, org)
    rev = (await _record(provider, key))["attrRev"]
    assert await provider.write_resolved_values(org, [_row(org, key, rev + 1)]) == []
    assert await provider.write_resolved_values(org, [_row(org, key, rev - 1)]) == []
    assert await provider.read_resolved_values(org, [key]) == {}
    assert (await _record(provider, key))["attrRev"] == rev


async def test_a_write_under_a_newer_fence_is_refused(graph) -> None:
    provider, org = graph
    [key] = await _new_records(provider, org)
    rev = (await _record(provider, key))["attrRev"]
    assert await provider.write_resolved_values(org, [_row(org, key, rev, epoch=3, rv_hash="h3")]) == [key]
    assert await provider.write_resolved_values(org, [_row(org, key, rev, epoch=2, rv_hash="h2", values={})]) == []
    held = (await provider.read_resolved_values(org, [key]))[key]
    assert (held["rvFence"], held["rvHash"], held["rv_kw"]) == (_fence(3, rev), "h3", VALUES["rv_kw"])


async def test_a_write_of_the_hash_already_stored_is_skipped_and_another_at_the_same_fence_repairs(graph) -> None:
    provider, org = graph
    [key] = await _new_records(provider, org)
    rev = (await _record(provider, key))["attrRev"]
    assert await provider.write_resolved_values(org, [_row(org, key, rev, epoch=1)]) == [key]
    assert await provider.write_resolved_values(org, [_row(org, key, rev, epoch=2)]) == [], "same hash: skipped"
    assert (await provider.read_resolved_values(org, [key]))[key]["rvFence"] == _fence(1, rev)
    cleared = {"rv_kw": ["priority=low"]}
    assert await provider.write_resolved_values(org, [_row(org, key, rev, epoch=1, rv_hash="h9", values=cleared)]) == [key]
    held = (await provider.read_resolved_values(org, [key]))[key]
    assert held == {**dict.fromkeys(attr_rev.RESOLVED_VALUE_NAMES), **cleared, "rvFence": _fence(1, rev), "rvHash": "h9"}, \
        "every name is written: one left out is cleared"



async def test_the_same_values_at_a_new_attr_rev_move_the_fence(graph) -> None:
    # A change no key reads: the hash stays, the record's revision moves, and the values must follow it to stay current.
    provider, org = graph
    [key] = await _new_records(provider, org)
    rev = (await _record(provider, key))["attrRev"]
    assert await provider.write_resolved_values(org, [_row(org, key, rev)]) == [key]
    await provider.batch_upsert_records([_ticket(org, key, name="Renamed")])
    moved = (await _record(provider, key))["attrRev"]
    assert moved > rev
    assert await provider.write_resolved_values(org, [_row(org, key, moved)]) == [key]
    held = (await provider.read_resolved_values(org, [key]))[key]
    assert (held["rvFence"], held["rvHash"]) == (_fence(1, moved), "h1")
    assert attr_rev.current_values(held, moved)
    assert await provider.write_resolved_values(org, [_row(org, key, moved)]) == [], "the same write again"

async def test_a_record_with_no_attr_rev_is_written_at_zero(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, org = graph
    async with _unstamped(provider, monkeypatch):
        [key] = await _new_records(provider, org)
    assert (await _record(provider, key)).get("attrRev") is None
    assert await provider.write_resolved_values(org, [_row(org, key, 1)]) == []
    assert await provider.write_resolved_values(org, [_row(org, key, 0)]) == [key]
    assert (await _record(provider, key)).get("attrRev") is None


async def test_another_connectors_or_orgs_record_and_a_missing_one_are_not_written(graph) -> None:
    provider, org = graph
    [key] = await _new_records(provider, org)
    rev = (await _record(provider, key))["attrRev"]
    assert await provider.write_resolved_values(org, [_row(org, key, rev, connector="conn-other")]) == []
    assert await provider.write_resolved_values(org, [_row(org, f"missing-{uuid.uuid4()}", 1)]) == []
    if _store(provider) != "postgres":      # a PostgreSQL unit is bound to one org, so another's rows are out of its reach anyway
        assert await provider.write_resolved_values(f"other{org}", [_row(org, key, rev)]) == []
    assert await provider.read_resolved_values(org, [key]) == {}


async def test_a_batch_writes_each_row_on_its_own_terms(graph) -> None:
    provider, org = graph
    keys = await _new_records(provider, org, 4)
    revs = {k: (await _record(provider, k))["attrRev"] for k in keys}
    rows = [_row(org, keys[0], revs[keys[0]]), _row(org, keys[1], revs[keys[1]] + 1),
            _row(org, keys[2], revs[keys[2]]), _row(org, keys[3], revs[keys[3]], connector="conn-other")]
    assert sorted(await provider.write_resolved_values(org, rows)) == sorted([keys[0], keys[2]])
    assert sorted(await provider.read_resolved_values(org, keys)) == sorted([keys[0], keys[2]])
    with pytest.raises(ValueError, match="one record"):
        await provider.write_resolved_values(org, [rows[0], rows[0]])


# ---- a write that races a delete or a bump -----------------------------------------------------------------------------------------
# The other writer holds its change uncommitted in a stream transaction while the resolved values are written, then commits:
# the window in which a statement that only reads the record could miss it.


@contextlib.asynccontextmanager
async def _held_open(provider: Any) -> AsyncIterator[str]:  # noqa: ANN401
    every = [name for name, _ in (*NODE_COLLECTIONS, *EDGE_COLLECTIONS)]
    txn = await provider.begin_transaction([], every)
    try:
        yield txn
    except BaseException:
        await provider.rollback_transaction(txn)
        raise


async def _blocked(provider: Any) -> bool:  # noqa: ANN401
    """Whether the store shows a statement waiting on another transaction's lock."""
    store = _store(provider)
    if store == "neo4j":
        rows = await provider.client.execute_query(
            "SHOW TRANSACTIONS YIELD status WHERE status STARTS WITH 'Blocked' RETURN count(*) AS n")
        return bool(rows and rows[0]["n"])
    if store == "postgres":
        return bool(await provider._db.run(lambda tx: tx.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0")))
    client = provider.http_client
    session = await client._get_session()
    async with session.get(f"{client.base_url}/_db/{client.database}/_api/query/current") as resp:
        return resp.status == 200 and bool(await resp.json())


async def _until_it_meets(provider: Any, task: asyncio.Task, timeout_s: float = 30.0) -> None:  # noqa: ANN401
    """Return once ``task`` has met the held transaction: it finished (a store that does not wait answers at once) or the
    store shows it waiting on a lock. A fixed sleep let a slow start commit the held change first, and the race went untested."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not task.done():
        if await _blocked(provider):
            return
        assert asyncio.get_running_loop().time() < deadline, "the competing write neither finished nor waited on the held change"
        await asyncio.sleep(0.05)


async def _write_while_open(provider: Any, org: str, txn: str, row: ResolvedValuesRow) -> list[str] | None:  # noqa: ANN401
    """Write ``row`` while ``txn`` holds its change, then commit ``txn``. The write may wait for the other writer and then lose to
    it (a conflict raises, ``None`` here); what it must never do is commit values the other writer's change makes wrong."""
    write = asyncio.create_task(provider.write_resolved_values(org, [row]))
    await _until_it_meets(provider, write)
    await provider.commit_transaction(txn)
    try:
        return await write
    except Exception as exc:
        assert "conflict" in str(exc).lower() or "1200" in str(exc) or "deleted" in str(exc).lower(), repr(exc)
        return None


async def test_values_written_while_their_record_is_deleted_do_not_outlive_it(graph) -> None:
    provider, org = graph
    key = (await _new_records(provider, org))[0]
    rev = (await _record(provider, key))["attrRev"]
    async with _held_open(provider) as txn:
        await provider.delete_nodes_and_edges([key], RECORDS, transaction=txn)
        written = await _write_while_open(provider, org, txn, _row(org, key, rev))
    assert written in ([], None)
    assert await provider.get_document(key, RECORDS) is None
    assert await _stored_values(provider, org, key) is None, "values with no record"
    assert await provider.read_resolved_values(org, [key]) == {}


async def test_values_written_while_their_record_is_bumped_are_never_read_as_current(graph) -> None:
    provider, org = graph
    key = (await _new_records(provider, org))[0]
    rev = (await _record(provider, key))["attrRev"]
    async with _held_open(provider) as txn:
        assert await provider.update_node(key, RECORDS, {"recordName": "renamed"}, transaction=txn)
        await _write_while_open(provider, org, txn, _row(org, key, rev))
    assert (await _record(provider, key))["attrRev"] == rev + 1
    assert await provider.read_resolved_values(org, [key]) == {}, "values of the record's previous revision"
    assert await provider.write_resolved_values(org, [_row(org, key, rev + 1, rv_hash="h2")]) == [key]
    assert list(await provider.read_resolved_values(org, [key])) == [key]


async def test_values_of_an_earlier_revision_are_not_read(graph) -> None:
    provider, org = graph
    key = (await _new_records(provider, org))[0]
    rev = (await _record(provider, key))["attrRev"]
    assert await provider.write_resolved_values(org, [_row(org, key, rev)]) == [key]
    assert list(await provider.read_resolved_values(org, [key])) == [key]
    assert await provider.update_node(key, RECORDS, {"recordName": "renamed"})
    assert await provider.read_resolved_values(org, [key]) == {}
    assert await _stored_values(provider, org, key) is not None, "kept until the next write replaces them"


@pytest.mark.parametrize("change", ["delete", "bump"])
async def test_on_arango_a_change_committed_inside_the_write_of_values_never_leaves_them_wrong(graph, change: str,
                                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """The other order: the write of the values reads the record and holds its write open, and the delete or the claim write
    commits inside it. A delete then makes the write fail; values written under a claim write are not read as current."""
    provider, org = graph
    if _store(provider) != "arango":
        pytest.skip(f"not applicable on {_store(provider)}: a write that only reads the record is ArangoDB's alone")
    key = (await _new_records(provider, org))[0]
    rev = (await _record(provider, key))["attrRev"]
    client = provider.http_client
    await provider._ensure_record_values()
    txn = await client.begin_transaction([RECORDS], [attr_rev.RECORD_VALUES])
    real = client.execute_aql
    monkeypatch.setattr(client, "execute_aql", lambda query, bind_vars=None, **kw: real(query, bind_vars, txn_id=txn, **kw))
    assert await provider.write_resolved_values(org, [_row(org, key, rev)]) == [key]
    monkeypatch.setattr(client, "execute_aql", real)
    if change == "delete":
        other = asyncio.create_task(provider.delete_nodes_and_edges([key], RECORDS))
    else:
        other = asyncio.create_task(provider.update_node(key, RECORDS, {"recordName": "renamed"}))
    await _until_it_meets(provider, other)
    try:
        await client.commit_transaction(txn)
    except Exception as exc:
        assert "1200" in str(exc) or "conflict" in str(exc).lower(), repr(exc)
    try:
        await other
    except Exception as exc:
        # the delete waited on the values' key and lost to the write: nothing of it landed, and its caller runs it again
        assert change == "delete" and ("1200" in str(exc) or "conflict" in str(exc).lower()), repr(exc)
        assert await provider.get_document(key, RECORDS) is not None
        await provider.delete_nodes_and_edges([key], RECORDS)
    if change == "delete":
        assert await provider.get_document(key, RECORDS) is None
        assert await _stored_values(provider, org, key) is None, "values with no record"
    else:
        assert (await _record(provider, key))["attrRev"] == rev + 1
    assert await provider.read_resolved_values(org, [key]) == {}


async def test_on_arango_a_delete_leaves_a_tombstone_that_expires_and_a_new_record_of_the_key_replaces(graph) -> None:
    provider, org = graph
    if _store(provider) != "arango":
        pytest.skip(f"not applicable on {_store(provider)}: only ArangoDB keeps the values outside the record")
    from app.services.graph_db.arango.arango_http_provider import (
        RECORD_VALUES_TOMBSTONE_TTL_S,
    )

    key = (await _new_records(provider, org))[0]
    assert await provider.write_resolved_values(org, [_row(org, key, (await _record(provider, key))["attrRev"])]) == [key]
    await provider.delete_nodes_and_edges([key], RECORDS)
    raw = (await provider.http_client.execute_aql(f"RETURN DOCUMENT('{attr_rev.RECORD_VALUES}', @k)", {"k": key}))[0]
    assert raw is not None and isinstance(raw["goneAt"], float | int)
    assert not set(raw) & set(attr_rev.RESOLVED_VALUE_PROPERTIES), "a tombstone holds no values"
    ttl = [i for i in await provider.http_client.get_indexes(attr_rev.RECORD_VALUES) if i["type"] == "ttl"]
    assert [(i["fields"], i["expireAfter"]) for i in ttl] == [(["goneAt"], RECORD_VALUES_TOMBSTONE_TTL_S)]
    await provider.batch_upsert_records([_ticket(org, key)])
    assert await provider.write_resolved_values(org, [_row(org, key, (await _record(provider, key))["attrRev"])]) == [key]
    raw = (await provider.http_client.execute_aql(f"RETURN DOCUMENT('{attr_rev.RECORD_VALUES}', @k)", {"k": key}))[0]
    assert "goneAt" not in raw and raw["rvHash"] == "h1"


# ---- the feed and the full pass --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("limit", [1, 7, 25])
async def test_the_feed_pages_a_run_on_one_changed_at_with_no_repeat_and_no_miss(graph, limit: int,
                                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    provider, org = graph
    at = int(time.time() * 1000) - 60_000
    before, same, after = await _new_records(provider, org, 3), await _new_records(provider, org, 60), await _new_records(provider, org, 5)
    await _stamp(provider, org, before, at - 1, monkeypatch)
    await _stamp(provider, org, same, at, monkeypatch)
    await _stamp(provider, org, after, at + 1, monkeypatch)
    rows = await _read_feed(provider, org, at, limit)
    assert [r["_key"] for r in rows] == [*sorted(same), *sorted(after)], "each record once, in (changedAt, key) order, none before since"
    assert [r["changedAt"] for r in rows] == [at] * len(same) + [at + 1] * len(after)
    assert all(isinstance(r["attrRev"], int) and r["attrRev"] >= 1 for r in rows)


async def test_a_cursor_before_since_starts_at_since_and_one_inside_the_run_starts_after_it(graph,
                                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    provider, org = graph
    at = int(time.time() * 1000) - 60_000
    early, run = await _new_records(provider, org, 2), await _new_records(provider, org, 5)
    await _stamp(provider, org, early, at - 10, monkeypatch)
    await _stamp(provider, org, run, at, monkeypatch)
    feed = provider.get_records_changed_since
    assert [r["_key"] for r in await feed(org, _connector(org), since_ms=at, after=(at - 10, early[-1]), limit=100)] == run
    assert [r["_key"] for r in await feed(org, _connector(org), since_ms=at, after=(at, run[1]), limit=100)] == run[2:]
    assert await feed(org, _connector(org), since_ms=at, after=(at, run[-1]), limit=100) == []
    assert await feed(org, f"conn-other-{org}", since_ms=0, after=None, limit=100) == []
    with pytest.raises(ValueError, match="page"):
        await feed(org, _connector(org), since_ms=at, after=None, limit=attr_rev.FEED_PAGE_MAX + 1)


@pytest.mark.parametrize("limit", [1, 3, 1000])
async def test_the_full_pass_reads_every_record_once_with_those_the_store_never_stamped(graph, limit: int,
                                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    provider, org = graph
    async with _unstamped(provider, monkeypatch):
        bare = await _new_records(provider, org, 5)
    stamped = await _new_records(provider, org, 5)
    rows = await _read_keys(provider, org, limit)
    assert [r["_key"] for r in rows] == sorted([*bare, *stamped])
    by_key = {r["_key"]: r for r in rows}
    assert all(by_key[k]["attrRev"] is None and by_key[k]["changedAt"] is None for k in bare)
    assert all(by_key[k]["attrRev"] >= 1 and by_key[k]["changedAt"] > 0 for k in stamped)
    assert {r["_key"] for r in await _read_feed(provider, org, 0, 1000)} == set(stamped), "the feed holds only stamped records"


async def test_the_deletion_log_reads_twelve_thousand_rows_of_one_timestamp_with_no_repeat_and_no_miss(graph) -> None:
    provider, org = graph
    at = int(time.time() * 1000) - 60_000
    nodes = [f"n-{i:05d}" for i in range(12_000)]
    for start in range(0, len(nodes), 2_000):
        await _seed_rows(provider, org, at, nodes[start:start + 2_000])
    rows: list[dict[str, Any]] = []
    since, after = at, None
    for _ in range(100):
        page = await provider.read_deletion_log(org, since_ms=since, limit=1_000, after_row=after)
        if not page:
            break
        rows.extend(page)
        since, after = page[-1]["deletedAt"], page[-1]["rowId"]
    seen = [r["nodeId"] for r in rows]
    assert len(seen) == len(set(seen)) == 12_000 and set(seen) == set(nodes)
    await provider.purge_deletion_log(org)


@pytest.mark.parametrize("call", ["feed", "keys", "write", "read"])
async def test_on_postgres_a_call_without_an_org_raises(graph, call: str) -> None:
    provider, org = graph
    if _store(provider) != "postgres":
        pytest.skip(f"not applicable on {_store(provider)}: only PostgreSQL binds a unit to an org")
    calls = {
        "feed": lambda: provider.get_records_changed_since(org, _connector(org), since_ms=0, after=None, limit=10),
        "keys": lambda: provider.get_connector_record_keys(org, _connector(org), after_key=None, limit=10),
        "write": lambda: provider.write_resolved_values(org, [_row(org, "k", 1)]),
        "read": lambda: provider.read_resolved_values(org, ["k"]),
    }
    task = asyncio.get_running_loop().create_task(calls[call](), context=contextvars.Context())
    with pytest.raises(MissingOrgContext):
        await task


def test_the_stored_values_are_json_as_postgres_keeps_them() -> None:
    row = _row("o", "k", 2, epoch=5)
    assert json.loads(json.dumps(row.stored())) == row.stored()
