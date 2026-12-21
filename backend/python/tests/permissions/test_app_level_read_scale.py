"""The search access list of one large APP_LEVEL connector, on Neo4j and ArangoDB: what the reads cost in access checks.

One app A with ``APP_READ_SCALE_RECORDS`` records (default 50,000), read by a user who passes its gate, through
``get_accessible_virtual_record_ids`` (live, and pinned to 50 virtual record ids) and ``get_accessible_virtual_record_copies``; on
Neo4j also through the search access-list cache, cold then warm. Two member mixes: every record a member of A (BELONGS_TO A), and
one in ``APP_READ_SCALE_NONMEMBER_EVERY`` (default 10) filed under a group S of A instead.

Hard gates, derived from the providers (``_app_members_need_no_check``, ``_APP_CHECK_CHUNK``): a member is admitted without a check
when the provider trusts members, and every other candidate is asked of ``check_access`` in chunks of ``_APP_CHECK_CHUNK``; a pinned read
asks it of every pinned record. So each read returns every record (50 when pinned), hands ``check_access`` exactly the candidates it must
check, and calls it ``ceil(checked / _APP_CHECK_CHUNK)`` times: 0 when every record is a trusted member, 3 for 5,000 non-members of 50,000,
1 when pinned.

The bounded reader ``record_filter_readable`` (``ceiling`` 50) over ``APP_READ_BUDGET_RECORDS`` records (default 50,000) of which one
in 100 is a member: it gives up with ``([], False)``, hands ``check_access`` at most its row limit
(``READ_BUDGET_FACTOR * ceiling + 1``) and calls it at most ``ceil(row limit / _APP_CHECK_CHUNK) + 1`` times, within ``BUDGET_SECONDS`` once warm.

Every other wall time is reported, never gated (a shared runner measures itself as much as the code): one JSON line per read on
stdout, and a table row in the job summary when ``GITHUB_STEP_SUMMARY`` is set. PostgreSQL: ``graph_db/postgres/test_app_level_read_scale_pg.py``.
Needs the throwaway stores of `tests/integration/graph_permissions/docker-compose.yml`."""

from __future__ import annotations

import json
import math
import os
import time
from typing import Any
from unittest.mock import MagicMock

import pytest
from neo4j import AsyncGraphDatabase

from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.graph_db.arango import arango_http_provider
from app.services.graph_db.dated_scope import READ_BUDGET_FACTOR
from app.services.graph_db.neo4j import neo4j_provider as neo4j_module
from tests.integration.graph_permissions.loaders import NEO4J_LABELS
from tests.unit.services.cache.test_accessible_records_cache import FakeRedis

from .graph import Namespace
from .layers import arango_layer, neo4j_layer, world_org
from .model import Gate, Node, Parent, Principal, World

pytestmark = [pytest.mark.integration, pytest.mark.perf, pytest.mark.timeout(1800)]

RECORDS = int(os.environ.get("APP_READ_SCALE_RECORDS", "50000"))
NONMEMBER_EVERY = int(os.environ.get("APP_READ_SCALE_NONMEMBER_EVERY", "10"))
BUDGET_RECORDS = int(os.environ.get("APP_READ_BUDGET_RECORDS", "50000"))
ADMIT_EVERY = 100  # of the bounded read's records, one in this many is a member of the app
CEILING = 50
PINS = 50
BUDGET_SECONDS = 30.0  # a warm bounded read gives up after a few statements: measured under a second at 50,000 records
RUNS = 2  # the first read of each kind is cold, the second warm
MIXES = {"members": 0, "mixed": NONMEMBER_EVERY}
CHUNK = {"neo4j": neo4j_module._APP_CHECK_CHUNK, "arango": arango_http_provider._APP_CHECK_CHUNK}


def scale_world(records: int, nonmember_every: int) -> World:
    """App A and its records; with ``nonmember_every``, record i is filed under group S of A instead of A when i is a multiple of it."""
    def record(i: int) -> Node:
        if nonmember_every and i % nonmember_every == 0:
            return Node(f"r{i:07d}", "record", connector="A", parents=(Parent("S"),), belongs=("S",))
        return Node(f"r{i:07d}", "record", connector="A", belongs=("A",))
    return World(principals=(Principal("u"),), gates=(Gate("u", "A"),), nodes=(
        Node("A", "app", model="APP_LEVEL"),
        Node("S", "group", connector="A", parents=(Parent("A"),), belongs=("A",)),
        *(record(i) for i in range(records))))


def pinned_indexes(records: int) -> list[int]:
    return list(range(0, records, max(1, records // PINS)))[:PINS]


def nonmembers(records: int, nonmember_every: int) -> int:
    return len(range(0, records, nonmember_every)) if nonmember_every else 0


def report(row: dict[str, Any]) -> None:
    """One measurement: a JSON line on stdout and, in CI, a row of the job summary."""
    print("APP_LEVEL_READ", json.dumps(row, sort_keys=True))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a+", encoding="utf-8") as f:
            f.seek(0)
            if "| store |" not in f.read():
                f.write("\n| store | records | mix | read | s | ids | check_access calls |\n| --- | --- | --- | --- | --- | --- | --- |\n")
            f.write(f"| {row['store']} | {row['n']} | {row.get('mix', '')} | {row['read']} | {row['s']} | {row['ids']} "
                    f"| {row.get('check_access_calls', '')} |\n")


async def _load_neo4j_by_label(settings: dict, nodes: list[dict], edges: list[dict]) -> None:
    """The harness loader matches each edge's ends without a label, a scan per edge that does not finish at this size; this one matches by label."""
    label = {n["id"]: NEO4J_LABELS[n["kind"]].split(":")[0] for n in nodes}
    driver = AsyncGraphDatabase.driver(settings["uri"], auth=(settings["username"], settings["password"]))
    try:
        async with driver.session(database=settings["database"]) as session:
            for kind, lab in NEO4J_LABELS.items():
                rows = [n["props"] for n in nodes if n["kind"] == kind]
                for i in range(0, len(rows), 10000):
                    await session.run(f"UNWIND $rows AS row CREATE (n:{lab}) SET n = row", rows=rows[i:i + 10000])
            groups: dict[tuple[str, str, str], list[dict]] = {}
            for e in edges:
                groups.setdefault((e["type"], label[e["from"]], label[e["to"]]), []).append({"from": e["from"], "to": e["to"], "props": e["props"]})
            for (rel, a, b), rows in groups.items():
                for i in range(0, len(rows), 10000):
                    await session.run(f"UNWIND $rows AS row MATCH (a:{a} {{id: row.from}}) MATCH (b:{b} {{id: row.to}}) "
                                      f"CREATE (a)-[r:{rel}]->(b) SET r = row.props", rows=rows[i:i + 10000])
    finally:
        await driver.close()


def _neo4j(provider: Any, settings: dict) -> Any:  # noqa: ANN401
    layer = neo4j_layer(provider, settings)
    layer._load = lambda nodes, edges: _load_neo4j_by_label(settings, nodes, edges)
    return layer


def _count_checks(provider: Any) -> dict[str, int]:  # noqa: ANN401
    """Counts the provider's check_access calls and the ids handed to it (until ``del provider.check_access``)."""
    seen = {"calls": 0, "ids": 0}
    real = provider.check_access

    async def counted(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        seen["calls"] += 1
        seen["ids"] += len(k.get("node_ids") or ()) + len(k.get("virtual_record_ids") or ())
        return await real(*a, **k)
    provider.check_access = counted
    return seen


async def _scale(store: str, provider: Any, layer: Any, mix: str) -> None:  # noqa: ANN401
    every = MIXES[mix]
    world = scale_world(RECORDS, every)
    t0 = time.perf_counter()
    await layer.preload([world])
    report({"store": store, "n": RECORDS, "mix": mix, "read": "load", "s": round(time.perf_counter() - t0, 3), "ids": RECORDS})
    ns = Namespace(layer._prefix[world])
    pins = pinned_indexes(RECORDS)
    seen = _count_checks(provider)
    try:
        with world_org(ns):
            trusted = await provider._app_members_need_no_check(ns.org, ns.id("A"))
            # the candidates a read must check: of the whole app the non-members when members are trusted, else every record; a pinned
            # read asks check_access of every pinned record
            checked = {"all": nonmembers(RECORDS, every) if trusted else RECORDS, "pinned": len(pins)}
            user = ns.id("u")
            reads = {
                "live": (lambda: provider.get_accessible_virtual_record_ids(user, ns.org, raise_on_error=True), RECORDS, "all"),
                "pinned": (lambda: provider.get_accessible_virtual_record_ids(
                    user, ns.org, raise_on_error=True, virtual_record_ids=[ns.id(f"v-r{i:07d}") for i in pins]), len(pins), "pinned"),
                "copies": (lambda: provider.get_accessible_virtual_record_copies(user, ns.org), RECORDS, "all"),
            }
            if store == "neo4j":
                kept = provider.accessible_records_cache
                provider.accessible_records_cache = None
            try:
                for name, (read, ids, scope) in reads.items():
                    await _gated_runs(store, mix, name, read, ids, checked[scope], seen)
                if store == "neo4j":
                    provider.accessible_records_cache = AccessibleRecordsCache(MagicMock(), FakeRedis(), 300, True)
                    await _gated_runs(store, mix, "live_cache_cold_then_warm", reads["live"][0], RECORDS, checked["all"], seen)
            finally:
                if store == "neo4j":
                    provider.accessible_records_cache = kept
    finally:
        del provider.check_access
        await layer.release([world])


async def _gated_runs(store: str, mix: str, name: str, read: Any, ids: int, checked: int, seen: dict[str, int]) -> None:  # noqa: ANN401
    for run in range(RUNS):
        seen.update(calls=0, ids=0)
        t = time.perf_counter()
        got = await read()
        report({"store": store, "n": RECORDS, "mix": mix, "read": name, "run": run, "s": round(time.perf_counter() - t, 3),
                "ids": len(got), "check_access_calls": seen["calls"], "ids_verified": seen["ids"]})
        assert len(got) == ids, f"{store} {mix} {name} run {run}: {len(got)} ids, expected {ids}"
        assert seen["ids"] == checked, f"{store} {mix} {name} run {run}: {seen['ids']} ids checked, expected {checked}"
        assert seen["calls"] == math.ceil(checked / CHUNK[store]), (
            f"{store} {mix} {name} run {run}: {seen['calls']} check_access calls, expected ceil({checked} / {CHUNK[store]})")


def budget_world(records: int) -> World:
    return World(principals=(Principal("u"),), gates=(Gate("u", "A"),), nodes=(
        Node("A", "app", model="APP_LEVEL"),
        *(Node(f"r{i:07d}", "record", connector="A", belongs=("A",) if i % ADMIT_EVERY == 0 else ()) for i in range(records))))


async def _budget(store: str, provider: Any, layer: Any) -> None:  # noqa: ANN401
    world = budget_world(BUDGET_RECORDS)
    await layer.preload([world])
    ns = Namespace(layer._prefix[world])
    row_limit = READ_BUDGET_FACTOR * CEILING + 1
    seen = _count_checks(provider)
    try:
        with world_org(ns):
            for run in range(RUNS):
                seen.update(calls=0, ids=0)
                t = time.perf_counter()
                got = await provider.record_filter_readable(
                    ns.id("u"), ns.org, connector_ids=[ns.id("A")], filters=None, time_range=None, ceiling=CEILING)
                s = round(time.perf_counter() - t, 3)
                report({"store": store, "n": BUDGET_RECORDS, "read": "record_filter_readable", "run": run, "s": s, "ids": len(got[0]),
                        "complete": got[1], "check_access_calls": seen["calls"], "ids_verified": seen["ids"], "row_limit": row_limit})
                assert got == ([], False), f"{store} run {run}: {len(got[0])} vrids, complete={got[1]}; expected ([], False) past the ceiling"
                assert seen["ids"] <= row_limit, f"{store} run {run}: {seen['ids']} ids checked, over the row limit {row_limit}"
                assert seen["calls"] <= math.ceil(row_limit / CHUNK[store]) + 1, f"{store} run {run}: {seen['calls']} check_access calls"
                # the first read also waits for the server to plan its statements (16 s measured on Neo4j): reported, not gated
                assert not run or s < BUDGET_SECONDS, f"{store} run {run}: the bounded read took {s} s"
    finally:
        del provider.check_access
        await layer.release([world])


@pytest.mark.parametrize("mix", list(MIXES))
async def test_app_level_reads_check_each_candidate_once_neo4j(neo4j_provider, neo4j_settings, mix) -> None:
    await _scale("neo4j", neo4j_provider, _neo4j(neo4j_provider, neo4j_settings), mix)


@pytest.mark.parametrize("mix", list(MIXES))
async def test_app_level_reads_check_each_candidate_once_arango(arango_provider, arango_settings, mix) -> None:
    await _scale("arango", arango_provider, arango_layer(arango_provider, arango_settings), mix)


async def test_bounded_read_gives_up_within_its_budget_neo4j(neo4j_provider, neo4j_settings) -> None:
    neo4j_provider.accessible_records_cache = None
    await _budget("neo4j", neo4j_provider, _neo4j(neo4j_provider, neo4j_settings))


async def test_bounded_read_gives_up_within_its_budget_arango(arango_provider, arango_settings) -> None:
    await _budget("arango", arango_provider, arango_layer(arango_provider, arango_settings))
