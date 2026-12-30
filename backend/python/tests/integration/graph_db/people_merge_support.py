"""The people merge cases, store-agnostic: ``test_merge_people_real_backends.py`` runs them on Neo4j and ArangoDB,
``postgres/test_merge_people.py`` on PostgreSQL. Each store passes a ``Store``: the provider plus raw reads of its
persons, of the entity relations between records and persons, of edges whose person end is missing and of
person self-loops.

One org with two Atlassian Cloud connectors (Jira and Confluence) and a Jira Data Center one. Before the merge the
same account has a person node under each Cloud connector's own key; after it, one node under the namespace key.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames as C
from app.connectors.core.base.data_processor import people_merge_job as job
from app.connectors.core.base.data_processor.people_merge_job import (
    merge_namespace_people,
)
from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.interfaces.connector.identity import ATLASSIAN_CLOUD
from app.models.entities import Person
from tests.support.eventually import until

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import pytest

NS = ATLASSIAN_CLOUD
Named = dict[str, set[tuple[str, str]]]


@dataclass
class Store:
    graph: Any
    org: str
    # (record id, edge type, person id) of every entity relation between a record and a person of the org, either way,
    # as often as it is stored
    edges: Callable[[Any, str], Awaitable[list[tuple[str, str, str]]]]
    # person id -> {"sourceKey", "email", "updatedAtTimestamp"}: every person of the org
    persons: Callable[[Any, str], Awaitable[dict[str, dict[str, Any]]]]
    # entity relations of the org with a person end that names no node
    dangling: Callable[[Any, str], Awaitable[int]]
    # entity relations from a person of the org to itself
    self_loops: Callable[[Any, str], Awaitable[int]]

    async def named(self, graph: Any, org: str) -> Named:  # noqa: ANN401
        """record id -> {(edge type, person id)}"""
        out: Named = {}
        for r, t, p in await self.edges(graph, org):
            out.setdefault(r, set()).add((t, p))
        return out


def ids(org: str) -> dict[str, str]:
    return {name: f"{org}-{name}" for name in (
        "jira", "conf", "dc", "pJ", "pC", "pN", "pL", "pD", "pG", "pG2", "pOld", "pH",
        *(f"r{i}" for i in range(1, 13)), *(f"s{i}" for i in range(1, 9)))}


async def seed_apps(graph: Any, org: str) -> dict[str, str]:  # noqa: ANN401
    k = ids(org)
    await graph.batch_upsert_nodes([{"id": org, "_key": org, "name": "Org", "accountType": "enterprise", "isActive": True}],
                                   C.ORGS.value)
    # The types as the connector factory stores them (``ConnectorBuilder("Jira")``), not the enum values.
    apps = [(k["jira"], "Jira"), (k["conf"], "Confluence"), (k["dc"], "Jira Data Center")]
    await graph.batch_upsert_nodes([
        {"id": a, "_key": a, "orgId": org, "name": t, "type": t, "appGroup": "Atlassian", "scope": "team",
         "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for a, t in apps
    ], C.APPS.value)
    await graph.batch_create_edges([
        {"from_id": org, "from_collection": C.ORGS.value, "to_id": a, "to_collection": C.APPS.value,
         "createdAtTimestamp": 1} for a, _ in apps
    ], C.ORG_APP_RELATION.value)
    await graph.batch_upsert_nodes([
        {"id": k[r], "_key": k[r], "orgId": org, "recordName": r, "recordType": "TICKET", "connectorId": k["jira"],
         "externalRecordId": k[r], "origin": "CONNECTOR", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
         "version": 1, "isDeleted": False} for r in ids(org) if r.startswith("r")
    ], C.RECORDS.value)
    return k


async def add_people(graph: Any, k: dict[str, str], people: dict[str, tuple[str, int, str | None]], org: str) -> None:  # noqa: ANN401
    """``people``: name -> (source key, created, email or None)."""
    await graph.batch_upsert_nodes([
        {"id": k[n], "_key": k[n], "orgId": org, "sourceKey": key, "fullName": "Ann", "createdAtTimestamp": created,
         "updatedAtTimestamp": created, **({"email": email} if email else {})}
        for n, (key, created, email) in people.items()
    ], C.PEOPLE.value)


async def seed(graph: Any, org: str) -> dict[str, str]:  # noqa: ANN401
    k = await seed_apps(graph, org)
    await add_people(graph, k, {
        "pJ": (f"{k['jira']}:acc-1", 10, None), "pC": (f"{k['conf']}:acc-1", 5, None),   # one account, a node per connector
        "pN": (f"{NS}:acc-2", 7, None),                                                   # already under the namespace
        "pL": (f"{k['jira']}:557058:abc", 3, None),                                       # an account id holding a colon
        "pD": (f"{k['dc']}:acc-1", 1, None),                                              # Data Center: its own key, untouched
        "pG": (f"{k['jira']}:acc-3", 3, None), "pG2": (f"{k['conf']}:acc-3", 2, None),    # pG holds a grant
    }, org)
    await name(graph, [("r1", "pJ", "ASSIGNED_TO"), ("r2", "pC", "AUTHORED_BY"), ("r3", "pJ", "REPORTED_BY"),
                       ("r3", "pC", "REPORTED_BY"), ("r4", "pD", "ASSIGNED_TO"), ("r5", "pL", "ASSIGNED_TO"),
                       ("r6", "pG", "ASSIGNED_TO"), ("r6", "pG2", "REPORTED_BY")], k)
    # A role stored from the person to the record (as MENTIONED_IN mostly is).
    await graph.batch_create_entity_relations([
        {"_from": f"{C.PEOPLE.value}/{k['pJ']}", "_to": f"{C.RECORDS.value}/{k['r2']}", "edgeType": "MENTIONED_IN",
         "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
    ])
    await graph.batch_create_edges([
        {"from_id": k["pG"], "from_collection": C.PEOPLE.value, "to_id": k["r6"], "to_collection": C.RECORDS.value,
         "type": "USER", "role": "READER", "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
    ], C.PERMISSION.value)
    return k


async def name(graph: Any, triples: list[tuple[str, str, str]], k: dict[str, str]) -> None:  # noqa: ANN401
    await graph.batch_create_entity_relations([
        {"_from": f"{C.RECORDS.value}/{k[r]}", "_to": f"{C.PEOPLE.value}/{k[p]}", "edgeType": edge,
         "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for r, p, edge in triples
    ])


def no_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """A folded node may be deleted in the run that empties it."""
    monkeypatch.setattr(job, "MERGE_DELETE_GRACE_S", 0, raising=False)


async def merge(store: Store) -> Any:  # noqa: ANN401
    return await merge_namespace_people(store.graph, store.org, NS)


async def keys(store: Store) -> dict[str, str]:
    return {p: str(d.get("sourceKey")) for p, d in (await store.persons(store.graph, store.org)).items()}


def _account(key: str, k: dict[str, str]) -> str:
    """The account a source key names: Data Center ids are their own identity, apart from Cloud accounts."""
    for prefix, tag in ((f"{NS}:", ""), (f"{k['jira']}:", ""), (f"{k['conf']}:", ""), (f"{k['dc']}:", "dc/")):
        if key.startswith(prefix):
            return tag + key[len(prefix):]
    raise AssertionError(key)


async def _accounts_named(store: Store, k: dict[str, str]) -> dict[str, set[tuple[str, str]]]:
    person_keys = await keys(store)
    return {r: {(t, _account(person_keys[p], k)) for t, p in pairs} for r, pairs in (await store.named(store.graph, store.org)).items()}


async def check_apps_typed_as_the_factory_writes_them(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    no_grace(monkeypatch)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-13", 1, None), "pC": (f"{k['conf']}:acc-13", 5, None)}, org)
    run = await merge(store)
    assert (run.folded, await keys(store)) == (1, {k["pJ"]: f"{NS}:acc-13"})


# ---- the merge, end to end ---------------------------------------------------------------------------------------------


async def check_one_node_per_account(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    no_grace(monkeypatch)
    k = await seed(store.graph, store.org)
    before = await _accounts_named(store, k)
    run = await merge(store)
    assert await keys(store) == {
        k["pC"]: f"{NS}:acc-1", k["pN"]: f"{NS}:acc-2", k["pL"]: f"{NS}:557058:abc", k["pD"]: f"{k['dc']}:acc-1",
        k["pG"]: f"{k['jira']}:acc-3", k["pG2"]: f"{NS}:acc-3",
    }
    assert (run.folded, run.complete) == (1, True)
    edges = await store.named(store.graph, store.org)
    assert edges[k["r1"]] == {("ASSIGNED_TO", k["pC"])}
    assert edges[k["r2"]] == {("AUTHORED_BY", k["pC"]), ("MENTIONED_IN", k["pC"])}
    assert edges[k["r3"]] == {("REPORTED_BY", k["pC"])}            # two edges of one role, now one
    assert edges[k["r4"]] == {("ASSIGNED_TO", k["pD"])}
    assert edges[k["r6"]] == {("ASSIGNED_TO", k["pG"]), ("REPORTED_BY", k["pG2"])}
    # Twin: every record names the same accounts in the same roles as before, so no record names a person it did not.
    # A person reaches an asker only through a record that names them, so a merge adds no one to any asker's people.
    assert await _accounts_named(store, k) == before
    assert await store.dangling(store.graph, store.org) == 0


async def check_rerun_and_old_pod(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    no_grace(monkeypatch)
    k = await seed(store.graph, store.org)
    await merge(store)
    settled = await keys(store)
    again = await merge(store)
    assert (again.groups, again.folded, await keys(store)) == (0, 0, settled)
    # A pod of an older build writes the account under the Jira connector's own key again.
    await add_people(store.graph, k, {"pOld": (f"{k['jira']}:acc-1", 1, None)}, store.org)
    await name(store.graph, [("r4", "pOld", "REPORTED_BY")], k)
    await merge(store)
    assert await keys(store) == settled
    assert ("REPORTED_BY", k["pC"]) in (await store.named(store.graph, store.org))[k["r4"]]


async def check_a_folded_node_waits_for_the_grace(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Within the grace the folded node stays, off its key and with no edge; past it, it goes."""
    k = await seed(store.graph, store.org)
    await merge(store)
    persons = await store.persons(store.graph, store.org)
    assert persons[k["pJ"]]["sourceKey"].startswith("~merged:")
    assert all(p != k["pJ"] for pairs in (await store.named(store.graph, store.org)).values() for _, p in pairs)
    no_grace(monkeypatch)
    assert (await merge(store)).deleted == 1
    assert k["pJ"] not in await store.persons(store.graph, store.org)


# ---- a resolver's read, the merge, then the record's edge write --------------------------------------------------------


async def check_read_then_link_race(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """A connector reads the legacy node's id, the job folds it, the record's edge is written to that id, the job runs
    again past the grace: one edge to the survivor, no folded node, no dangling edge."""
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-9", 1, None), "pC": (f"{k['conf']}:acc-9", 5, None)}, org)
    read = await g.get_person_by_source_key(f"{k['conf']}:acc-9", org)
    assert read is not None and read.id == k["pC"]
    await merge(store)
    await g.replace_record_entity_relations(
        k["r7"], [C.USERS.value, C.PEOPLE.value], "INFERRED",
        [{"_from": f"{C.RECORDS.value}/{k['r7']}", "_to": f"{C.PEOPLE.value}/{read.id}", "edgeType": "ASSIGNED_TO",
          "origin": "INFERRED", "source": k["conf"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
    )
    no_grace(monkeypatch)
    await merge(store)
    assert (await store.named(g, org)).get(k["r7"]) == {("ASSIGNED_TO", k["pJ"])}
    assert await keys(store) == {k["pJ"]: f"{NS}:acc-9"}
    assert await store.dangling(g, org) == 0


# ---- a person with an email is never deleted ---------------------------------------------------------------------------


async def check_emailed_survives_older_no_email(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    no_grace(monkeypatch)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-5", 1, None), "pC": (f"{k['conf']}:acc-5", 5, "ann@example.com")}, org)
    await name(g, [("r1", "pJ", "ASSIGNED_TO"), ("r2", "pC", "AUTHORED_BY")], k)
    await merge(store)
    persons = await store.persons(g, org)
    assert set(persons) == {k["pC"]}
    assert (persons[k["pC"]]["email"], persons[k["pC"]]["sourceKey"]) == ("ann@example.com", f"{NS}:acc-5")
    named = await store.named(g, org)
    assert (named[k["r1"]], named[k["r2"]]) == ({("ASSIGNED_TO", k["pC"])}, {("AUTHORED_BY", k["pC"])})


async def check_emailed_takes_the_key_from_the_holder(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    no_grace(monkeypatch)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pH": (f"{NS}:acc-6", 1, None), "pC": (f"{k['conf']}:acc-6", 5, "bo@example.com")}, org)
    await name(g, [("r1", "pH", "ASSIGNED_TO")], k)
    await merge(store)
    persons = await store.persons(g, org)
    assert set(persons) == {k["pC"]}
    assert (persons[k["pC"]]["email"], persons[k["pC"]]["sourceKey"]) == ("bo@example.com", f"{NS}:acc-6")
    assert (await store.named(g, org))[k["r1"]] == {("ASSIGNED_TO", k["pC"])}


async def check_two_emails_both_stay(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    no_grace(monkeypatch)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-7", 1, "cy@example.com"),
                            "pC": (f"{k['conf']}:acc-7", 5, "cy@other.example.com")}, org)
    await name(g, [("r1", "pJ", "ASSIGNED_TO"), ("r2", "pC", "AUTHORED_BY")], k)
    await merge(store)
    persons = await store.persons(g, org)
    assert {p: (d["email"], d["sourceKey"]) for p, d in persons.items()} == {
        k["pJ"]: ("cy@example.com", f"{NS}:acc-7"), k["pC"]: ("cy@other.example.com", f"{k['conf']}:acc-7")}
    named = await store.named(g, org)
    assert (named[k["r1"]], named[k["r2"]]) == ({("ASSIGNED_TO", k["pJ"])}, {("AUTHORED_BY", k["pC"])})


# ---- bounded moves, a missing edge type, a crash between any two steps -------------------------------------------------


async def check_moves_in_batches(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    no_grace(monkeypatch)
    monkeypatch.setattr(job, "MOVE_BATCH", 2, raising=False)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-8", 1, None), "pC": (f"{k['conf']}:acc-8", 5, None)}, org)
    await name(g, [(f"r{i}", "pC", "ASSIGNED_TO") for i in range(1, 6)], k)
    counting = Counting(g)
    await merge_namespace_people(counting, org, NS)
    assert counting.calls.count("move_merged_person_relations") == 3, counting.calls
    named = await store.named(g, org)
    assert all(named[k[f"r{i}"]] == {("ASSIGNED_TO", k["pJ"])} for i in range(1, 6))
    assert set(await store.persons(g, org)) == {k["pJ"]}


async def check_null_edge_type(store: Store, monkeypatch: pytest.MonkeyPatch, write: Callable[[str, str], Awaitable[object]]) -> None:
    """``write(record id, person id)`` stores an edge without a type, as an older version could."""
    no_grace(monkeypatch)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-4", 1, None), "pC": (f"{k['conf']}:acc-4", 5, None)}, org)
    await write(k["r1"], k["pC"])
    assert {p for _, p in (await store.named(g, org))[k["r1"]]} == {k["pC"]}
    run = await merge(store)
    assert getattr(run, "failed", 0) == 0
    assert set(await store.persons(g, org)) == {k["pJ"]}
    assert {p for _, p in (await store.named(g, org))[k["r1"]]} == {k["pJ"]}


async def check_no_self_loop(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """A person-to-person edge between the folded node and the survivor is dropped, not turned into a self-loop."""
    no_grace(monkeypatch)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-10", 1, None), "pC": (f"{k['conf']}:acc-10", 5, None)}, org)
    await g.batch_create_entity_relations([
        {"_from": f"{C.PEOPLE.value}/{k['pC']}", "_to": f"{C.PEOPLE.value}/{k['pJ']}", "edgeType": "MENTIONED_IN",
         "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
    ])
    await merge(store)
    assert set(await store.persons(g, org)) == {k["pJ"]}
    assert await store.self_loops(g, org) == 0


async def each_account_once(store: Store, k: dict[str, str], expect: dict[str, set[tuple[str, str]]], *, merged: bool) -> None:
    """Every record names each account exactly once per role, a folded node counting as its survivor's account. While the
    merge is under way (``merged`` False) the one record the seed names under both nodes may still hold both edges."""
    persons = await store.persons(store.graph, store.org)
    person_keys = {p: str(d.get("sourceKey")) for p, d in persons.items()}
    per_role: Counter[tuple[str, str, str]] = Counter()
    for r, t, p in await store.edges(store.graph, store.org):
        per_role[(r, t, "acc-11" if person_keys[p].startswith("~merged:") else _account(person_keys[p], k))] += 1
    seeded_twice = (k["r3"], "REPORTED_BY", "acc-11")
    assert {key: n for key, n in per_role.items() if n != 1 and (merged or (key, n) != (seeded_twice, 2))} == {}
    assert set(per_role) == {(k[r], t, a) for r, pairs in expect.items() for t, a in pairs}
    assert await store.dangling(store.graph, store.org) == 0


async def seed_crash_world(store: Store) -> tuple[dict[str, str], dict[str, set[tuple[str, str]]]]:
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-11", 1, None), "pC": (f"{k['conf']}:acc-11", 5, None)}, org)
    await name(g, [("r1", "pC", "ASSIGNED_TO"), ("r2", "pC", "AUTHORED_BY"), ("r3", "pC", "REPORTED_BY"),
                   ("r3", "pJ", "REPORTED_BY"), ("r4", "pJ", "ASSIGNED_TO")], k)
    expect = {"r1": {("ASSIGNED_TO", "acc-11")}, "r2": {("AUTHORED_BY", "acc-11")}, "r3": {("REPORTED_BY", "acc-11")},
              "r4": {("ASSIGNED_TO", "acc-11")}}
    return k, expect


async def check_crash_between_batches(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each run stops after a few store calls: every record names each account once at every stop, and the merge
    still finishes."""
    no_grace(monkeypatch)
    monkeypatch.setattr(job, "MOVE_BATCH", 1, raising=False)
    k, expect = await seed_crash_world(store)
    counting = Counting(store.graph)
    for _ in range(20):
        start = len(counting.calls)
        # Four calls reach the folded nodes (the apps, a range for each connector, one for the nodes), the fifth moves.
        run = await merge_namespace_people(counting, store.org, NS, should_stop=lambda s=start: len(counting.calls) - s > 4)
        await each_account_once(store, k, expect, merged=run.complete)
        if run.complete:
            break
    assert set(await store.persons(store.graph, store.org)) == {k["pJ"]}
    assert counting.calls.count("move_merged_person_relations") >= 4, counting.calls


async def check_crash_inside_a_transaction(store: Store, monkeypatch: pytest.MonkeyPatch, fail_at: Callable[[int], Callable[[], None]]) -> None:
    """``fail_at(n)`` makes the n-th write statement of the store's merge transactions fail, and returns the undo.
    After every failure every record names each account once; the merge finishes once nothing fails."""
    no_grace(monkeypatch)
    monkeypatch.setattr(job, "MOVE_BATCH", 2, raising=False)
    k, expect = await seed_crash_world(store)
    failures = 0
    for n in range(1, 40):
        undo = fail_at(n)
        try:
            run = await merge(store)
        finally:
            undo()
        finished = not run.failed and set(await store.persons(store.graph, store.org)) == {k["pJ"]}
        await each_account_once(store, k, expect, merged=finished)
        failures += bool(run.failed)
        if finished:
            assert failures >= 3, failures
            return
    raise AssertionError("the merge never finished")


# ---- two writers on one folded node ------------------------------------------------------------------------------------


async def check_concurrent_writers(store: Store, monkeypatch: pytest.MonkeyPatch, together: Any, first: str, second: str) -> None:  # noqa: ANN401
    """``first`` and ``second`` run at once on the edges of one folded node: a drain (the merge jobs of Jira and of
    Confluence each hold only their own connector's lease), a re-save of the record that names the survivor, one that
    names the folded node by an id read before the fold, or one that names nobody any more. ``together(graph, org,
    folded id, [actor, actor])`` runs them and fails unless both were under way before either ended. Afterwards each
    record names the account once, and one saved without its people names nobody."""
    no_grace(monkeypatch)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-14", 1, None), "pC": (f"{k['conf']}:acc-14", 5, None)}, org)
    await name(g, [(f"r{i}", "pC", "ASSIGNED_TO") for i in range(1, 4)], k)
    done = await g.mark_people_merged(org, k["pJ"], [k["pC"]], source_key=f"{NS}:acc-14", holder_id=None)
    assert done == {"marked": [k["pC"]], "rekeyed": True}

    def save(*people: str) -> Any:  # noqa: ANN401
        return lambda: g.replace_record_entity_relations(
            k["r1"], [C.USERS.value, C.PEOPLE.value], "INFERRED",
            [{"_from": f"{C.RECORDS.value}/{k['r1']}", "_to": f"{C.PEOPLE.value}/{k[person]}", "edgeType": "ASSIGNED_TO",
              "origin": "INFERRED", "source": k["conf"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for person in people])
    actors = {"drain": lambda: g.move_merged_person_relations(org, k["pC"], k["pJ"], limit=10),
              "save": save("pJ"), "stale save": save("pC"), "removal": save()}
    pair = [actors[first], actors[second]]
    for actor, result in zip(pair, await together(g, org, k["pC"], pair), strict=True):
        if isinstance(result, BaseException):
            # A writer that lost a conflict wrote nothing: the record is saved again, the drain runs on the next sync.
            assert g_is_conflict(await _answer(g.is_transient_error(result)), await _answer(g.is_write_conflict(result))), repr(result)
            await actor()
    stored = Counter(await store.edges(g, org))
    assert [e for e, n in stored.items() if n != 1] == []
    await merge(store)
    named = range(2 if "removal" in (first, second) else 1, 4)
    assert sorted(await store.edges(g, org)) == [(k[f"r{i}"], "ASSIGNED_TO", k["pJ"]) for i in named]
    assert set(await store.persons(g, org)) == {k["pJ"]}
    assert await store.dangling(g, org) == 0


async def meets_the_open_transaction(task: asyncio.Task[Any], blocked: Callable[[], Awaitable[int]], under_way: Callable[[], bool] = lambda: True) -> None:
    """Return while the caller's transaction is still open and ``task`` has met it: it waits for a lock (``blocked``, once the
    call under test is ``under_way``), or it has ended, refused or past the records held. Fails when neither happens."""
    async def met() -> bool:
        return task.done() or (under_way() and await blocked() > 0)

    assert await until(met, 20), "the two did not meet"


async def check_a_sync_and_a_drain_on_the_same_records(
    store: Store, monkeypatch: pytest.MonkeyPatch, blocked: Callable[[], Awaitable[int]],
) -> tuple[int, Any]:
    """A sync's transaction saves r2, writes the person's name, then saves r1, while a drain that moves r1 to r3 is under
    way, so each may hold what the other waits for. Whichever the store ends is run again, the sync by the retry its save methods carry, and every
    record names the account once. Returns how often the sync ran and what the drain answered."""
    no_grace(monkeypatch)
    monkeypatch.setattr(graph_data_store, "_RETRY_BASE_DELAY", 0.05)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-15", 1, None), "pC": (f"{k['conf']}:acc-15", 5, None)}, org)
    await name(g, [(f"r{i}", "pC", "ASSIGNED_TO") for i in range(1, 4)], k)
    await g.mark_people_merged(org, k["pJ"], [k["pC"]], source_key=f"{NS}:acc-15", holder_id=None)
    drains: list[asyncio.Task[Any]] = []
    runs: list[None] = []

    class Sync:
        data_store_provider = graph_data_store.GraphDataStore(logging.getLogger("people-merge"), g)

        @graph_data_store.retry_on_deadlock()
        async def save(self) -> None:
            runs.append(None)
            async with self.data_store_provider.transaction(explicit=True) as tx:
                for record in ("r2", "r1"):
                    await tx.replace_record_entity_relations(
                        k[record], [C.USERS.value, C.PEOPLE.value], "INFERRED",
                        [{"_from": f"{C.RECORDS.value}/{k[record]}", "_to": f"{C.PEOPLE.value}/{k['pJ']}",
                          "edgeType": "ASSIGNED_TO", "origin": "INFERRED", "source": k["jira"],
                          "createdAtTimestamp": 1, "updatedAtTimestamp": 1}])
                    if record == "r2":
                        await tx.batch_update_nodes([{"id": k["pJ"], "fullName": "Ann"}], C.PEOPLE.value)
                    if not drains:
                        drains.append(asyncio.create_task(g.move_merged_person_relations(org, k["pC"], k["pJ"], limit=10)))
                        await meets_the_open_transaction(drains[0], blocked)

    await Sync().save()
    (moved,) = await asyncio.gather(*drains, return_exceptions=True)
    if isinstance(moved, BaseException):      # the job counts the group as failed, and its next run finds the rest
        assert g_is_conflict(await _answer(g.is_transient_error(moved)), await _answer(g.is_write_conflict(moved))), repr(moved)
    await merge(store)
    assert sorted(await store.edges(g, org)) == [(k[f"r{i}"], "ASSIGNED_TO", k["pJ"]) for i in range(1, 4)]
    assert set(await store.persons(g, org)) == {k["pJ"]}
    return len(runs), moved


async def check_a_save_that_names_a_folded_person_is_moved_later(
    store: Store, monkeypatch: pytest.MonkeyPatch, blocked: Callable[[], Awaitable[int]],
) -> None:
    """A save writes a link to a folded person by an id it read before the fold, and commits after a merge run started. The
    grace keeps that person meanwhile, the next run moves the link, and only then is the person deleted."""
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-16", 1, None), "pC": (f"{k['conf']}:acc-16", 5, None)}, org)
    await merge(store)
    assert (await keys(store))[k["pC"]].startswith("~merged:")
    async with graph_data_store.GraphDataStore(logging.getLogger("people-merge"), g).transaction(explicit=True) as tx:
        await tx.replace_record_entity_relations(
            k["r1"], [C.USERS.value, C.PEOPLE.value], "INFERRED",
            [{"_from": f"{C.RECORDS.value}/{k['r1']}", "_to": f"{C.PEOPLE.value}/{k['pC']}", "edgeType": "ASSIGNED_TO",
              "origin": "INFERRED", "source": k["conf"], "createdAtTimestamp": 1, "updatedAtTimestamp": 1}])
        counting = Counting(g)
        running = asyncio.create_task(merge_namespace_people(counting, org, NS))
        await meets_the_open_transaction(running, blocked, lambda: "move_merged_person_relations" in counting.calls)
    assert "move_merged_person_relations" in counting.calls
    assert (await running).deleted == 0
    assert set(await store.persons(g, org)) == {k["pJ"], k["pC"]}
    no_grace(monkeypatch)
    run = await merge(store)
    assert (run.deleted, run.waiting) == (1, 0)
    assert await store.edges(g, org) == [(k["r1"], "ASSIGNED_TO", k["pJ"])]
    assert set(await store.persons(g, org)) == {k["pJ"]}
    assert await store.dangling(g, org) == 0


def g_is_conflict(*answers: object) -> bool:
    return any(a is True for a in answers)


async def _answer(value: Any) -> Any:  # noqa: ANN401
    """``OrgBound`` makes every provider call a coroutine, the synchronous ones too."""
    return await value if asyncio.iscoroutine(value) else value


async def held_together(hold: Any, blocked: Callable[[], Awaitable[int]], actors: list[Any]) -> list[Any]:  # noqa: ANN401
    """Run ``actors`` while ``hold`` (an async context manager) holds a lock both need: each is started once the ones
    before it are waiting, and the lock goes only when the store shows them all waiting."""
    async with hold:
        tasks = []
        for n, actor in enumerate(actors, start=1):
            tasks.append(asyncio.create_task(actor()))
            async with asyncio.timeout(20):
                while await blocked() < n:
                    assert not any(t.done() for t in tasks), "a writer ended without meeting the held edge: the two did not interleave"
                    await asyncio.sleep(0.05)
    return await asyncio.gather(*tasks, return_exceptions=True)


CONCURRENT = [("drain", "drain"), ("drain", "save"), ("save", "drain"), ("drain", "stale save"), ("stale save", "drain"),
              ("drain", "removal"), ("removal", "drain")]


# ---- a settled org costs index reads, not a scan -----------------------------------------------------------------------


class Counting:
    """The provider, counting the calls made through it."""

    def __init__(self, graph: Any) -> None:  # noqa: ANN401
        self._g, self.calls = graph, []

    def __getattr__(self, attr: str) -> Any:  # noqa: ANN401
        target = getattr(self._g, attr)
        if not callable(target):
            return target

        async def call(*a: Any, **kw: Any) -> Any:  # noqa: ANN401
            self.calls.append(attr)
            return await target(*a, **kw)
        return call


async def check_a_settled_namespace_is_cheap(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(job, "MERGE_PAGE", 2)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {f"s{i}": (f"{NS}:settled-{i}", i, None) for i in range(1, 9)}, org)
    counting = Counting(g)
    run = await merge_namespace_people(counting, org, NS)
    assert (run.groups, run.folded, run.complete) == (0, 0, True)
    # The org's connectors, one range read per Cloud connector, one for the folded nodes: however many people.
    assert counting.calls == ["get_org_apps", *["get_people_by_source_key_range"] * 3], counting.calls


# ---- a key taken meanwhile ---------------------------------------------------------------------------------------------


async def check_upsert_races_a_rekey(store: Store, monkeypatch: pytest.MonkeyPatch, writer: str) -> None:
    """Between the job's read of a group and its write (``writer``), a connector creates the namespace node: the run
    does not raise and leaves one holder; the next run folds the legacy node into it."""
    no_grace(monkeypatch)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-12", 1, None)}, org)
    await name(g, [("r1", "pJ", "ASSIGNED_TO")], k)
    real = getattr(g, writer)
    raced = {"done": False}

    async def racing(*a: Any, **kw: Any) -> Any:  # noqa: ANN401
        if not raced["done"]:
            raced["done"] = True
            await g.upsert_person_by_source_key(Person(source_key=f"{NS}:acc-12", org_id=org), raise_on_error=True)
        return await real(*a, **kw)
    monkeypatch.setattr(g, writer, racing)
    await merge(store)
    assert raced["done"]
    persons = await store.persons(g, org)
    assert sum(1 for d in persons.values() if d["sourceKey"] == f"{NS}:acc-12") == 1
    await merge(store)
    persons = await store.persons(g, org)
    assert [d["sourceKey"] for d in persons.values()] == [f"{NS}:acc-12"]
    assert {p for _, p in (await store.named(g, org))[k["r1"]]} == set(persons)


# ---- no write when nothing changes -------------------------------------------------------------------------------------


async def check_a_blocked_group_is_not_rewritten(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """pG holds a grant, so its group cannot fold: reruns leave every person as it was, update times included."""
    no_grace(monkeypatch)
    await seed(store.graph, store.org)
    await merge(store)
    first = await store.persons(store.graph, store.org)
    await merge(store)
    assert await store.persons(store.graph, store.org) == first


async def check_second_holders_of_a_legacy_key_fold(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two people under one legacy key, the one with the lower id kept for its email as the namespace's own is: the other
    folds, under the first connector and under a later one, also when a page ends between the two."""
    no_grace(monkeypatch)
    monkeypatch.setattr(job, "MERGE_PAGE", 1)
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {
        "pN": (f"{NS}:acc-22", 1, "n@example.com"), "pC": (f"{k['jira']}:acc-22", 2, "c@example.com"),
        "pJ": (f"{k['jira']}:acc-22", 3, None), "pD": (f"{k['conf']}:acc-22", 4, "d@example.com"), "pL": (f"{k['conf']}:acc-22", 5, None)}, org)
    await name(g, [("r1", "pJ", "ASSIGNED_TO"), ("r2", "pL", "ASSIGNED_TO"), ("r3", "pC", "ASSIGNED_TO")], k)
    run = await merge(store)
    assert (run.folded, run.deleted, run.blocked, run.failed, run.complete) == (2, 2, 0, 0, True)
    assert set(await store.persons(g, org)) == {k["pN"], k["pC"], k["pD"]}
    assert sorted(await store.edges(g, org)) == [(k["r1"], "ASSIGNED_TO", k["pN"]), (k["r2"], "ASSIGNED_TO", k["pN"]), (k["r3"], "ASSIGNED_TO", k["pC"])]


async def check_repoint_is_paged(store: Store) -> None:
    """A survivor that is folded later takes the persons folded into it along, however many."""
    g, org = store.graph, store.org
    k = await seed_apps(g, org)
    await add_people(g, k, {"pJ": (f"{k['jira']}:acc-15", 1, None), "pC": (f"{k['conf']}:acc-15", 5, None)}, org)
    earlier = [f"{org}-old-{i:04d}" for i in range(1203)]
    for start in range(0, len(earlier), 400):
        await g.batch_upsert_nodes([
            {"id": p, "_key": p, "orgId": org, "sourceKey": f"~merged:{k['pC']}:{p}", "createdAtTimestamp": 1,
             "updatedAtTimestamp": 1} for p in earlier[start:start + 400]], C.PEOPLE.value)
    await g.mark_people_merged(org, k["pJ"], [k["pC"]], source_key=f"{NS}:acc-15", holder_id=None)
    assert await keys(store) == {k["pJ"]: f"{NS}:acc-15", **{p: f"~merged:{k['pJ']}:{p}" for p in [k["pC"], *earlier]}}


SETTLED = 10_000


async def seed_settled(store: Store) -> str:
    """10,000 settled people whose keys all sort after the prefix returned, which three legacy people carry."""
    g, org = store.graph, store.org
    for start in range(0, SETTLED, 1000):
        await g.batch_upsert_nodes([
            {"id": f"{org}-q{i}", "_key": f"{org}-q{i}", "orgId": org, "sourceKey": f"{NS}:q-{i:05d}",
             "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for i in range(start, start + 1000)], C.PEOPLE.value)
    await g.batch_upsert_nodes([
        {"id": f"{org}-l{i}", "_key": f"{org}-l{i}", "orgId": org, "sourceKey": f"a-conn:l-{i}", "createdAtTimestamp": 1,
         "updatedAtTimestamp": 1} for i in range(3)], C.PEOPLE.value)
    return "a-conn:"


async def check_provider_contract(store: Store) -> None:
    g, org = store.graph, store.org
    k = await seed(g, org)
    ns = f"{NS}:acc-1"
    # A grant holder, a missing id or the survivor itself is not marked; the key still moves to the survivor.
    done = await g.mark_people_merged(org, k["pC"], [k["pG"], k["pC"], "nobody", ""], source_key=ns, holder_id=None)
    assert done == {"marked": [], "rekeyed": True}
    # Nothing to change: no write, the same answer.
    assert await g.mark_people_merged(org, k["pC"], [], source_key=ns, holder_id=k["pC"]) == {"marked": [], "rekeyed": False}
    # The caller read no holder, but there is one: wait.
    assert await g.mark_people_merged(org, k["pJ"], [k["pC"]], source_key=ns, holder_id=None) is None
    assert await g.mark_people_merged(org, k["pC"], [k["pJ"]], source_key=ns, holder_id=k["pC"]) == {
        "marked": [k["pJ"]], "rekeyed": False}
    # Not marked into that survivor, or a survivor that is not a live person: nothing moves.
    assert await g.move_merged_person_relations(org, k["pN"], k["pC"], limit=10) is None
    assert await g.move_merged_person_relations(org, k["pJ"], "nobody", limit=10) is None
    # A folded node with edges left is not deleted; one with none is; an unmarked node never is.
    assert await g.delete_merged_person(org, k["pJ"]) is False
    assert await g.move_merged_person_relations(org, k["pJ"], k["pC"], limit=10) == 3
    assert await g.move_merged_person_relations(org, k["pJ"], k["pC"], limit=10) == 0
    assert await g.delete_merged_person(org, k["pN"]) is False
    assert await g.delete_merged_person(org, k["pJ"]) is True
    assert k["pJ"] not in await store.persons(g, org)
