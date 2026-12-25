"""Many grant writers on one connector at once, on any graph store: each one a sync batch as the processor writes it.

Every writer runs one ``GraphDataStore.execute_in_transaction`` block: it upserts its own records, replaces each record's USER grants
(``replace_edges_to(PERMISSION)``, the processor's per-record permission write), adds a grant of its own user on a record every writer
shares (``batch_create_edges``) and replaces the grants of a second shared record with its own pair of users. Each grant is one the
external-collaborator reaper counts, so every writer takes the connector's grant lock (``common.grant_locks``) and holds it until it
commits. The final grants are compared with the same batches run one at a time: the same on every record but the replaced one, which holds
exactly one writer's pair (writers that replace it at once still take turns, so none of them adds to another's).
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org

R, A, U, P = (CollectionNames.RECORDS.value, CollectionNames.APPS.value, CollectionNames.USERS.value, CollectionNames.PERMISSION.value)
USERS_PER_WORLD = 5


@dataclass
class World:
    org: str
    conn: str
    users: list[str]
    shared: str
    replaced: str
    writers: int
    records_each: int
    records: list[str] = field(default_factory=list)


def _record(key: str, i: int, w: World) -> dict:
    return {"_key": key, "id": key, "orgId": w.org, "recordName": f"r{i}", "externalRecordId": f"e-{key}", "recordType": "FILE",
            "origin": "CONNECTOR", "connectorName": "DRIVE", "connectorId": w.conn, "version": 0, "createdAtTimestamp": 1000 + i,
            "updatedAtTimestamp": 2000 + i, "isDeleted": False, "isPlaceholder": False, "indexingStatus": "COMPLETED",
            "virtualRecordId": f"v-{key}", "mimeType": "text/plain"}


def _grant(user: str, record: str) -> dict:
    return {"from_id": user, "from_collection": U, "to_id": record, "to_collection": R, "type": "USER", "role": "READER",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1}


def _records_of(w: World, k: int) -> list[str]:
    return [f"{w.conn}-w{k}-r{i}" for i in range(w.records_each)]


def replacing_pair(w: World, k: int) -> list[str]:
    """The users writer ``k`` replaces the second shared record's grants with."""
    return sorted({w.users[k % len(w.users)], w.users[(k + 2) % len(w.users)]})


def _holders(w: World, k: int, i: int) -> list[str]:
    """Two of the world's users, by writer and record, so writers' grants differ."""
    start = (k + i) % len(w.users)
    return [w.users[start], w.users[(start + 1) % len(w.users)]]


async def seed(provider: Any, writers: int, records_each: int, *, app_document: bool = True) -> World:  # noqa: ANN401
    """A fresh world. ``app_document=False`` (ArangoDB only) then removes the connector's app document and leaves its grants: a
    connector removed while its records stay. A step that fails removes what was seeded, so no caller has a world it cannot clean up."""
    tag = uuid.uuid4().hex[:10]
    w = World(org=uuid.uuid4().hex[:24], conn=f"gw-app-{tag}", users=[f"gw-u{n}-{tag}" for n in range(USERS_PER_WORLD)], shared=f"gw-shared-{tag}",
              replaced=f"gw-replaced-{tag}", writers=writers, records_each=records_each)
    w.records = [r for k in range(writers) for r in _records_of(w, k)] + [w.shared, w.replaced]
    try:
        await _seed(provider, w, app_document=app_document)
    except BaseException:
        try:
            await remove(provider, w)
        except Exception:      # the caller needs the seeding's own failure, not this one
            logging.getLogger("grant-writers").warning("grant_writers.world_left_behind", exc_info=True)
        raise
    return w


async def _seed(provider: Any, w: World, *, app_document: bool) -> None:  # noqa: ANN401
    with for_org(w.org, job="grant-writers"):
        await provider.batch_upsert_nodes([{"_key": w.org, "id": w.org, "name": "gw", "accountType": "individual", "isActive": True,
                                            "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], CollectionNames.ORGS.value)
        await provider.batch_upsert_nodes([{"_key": w.conn, "id": w.conn, "name": "gw", "type": "DRIVE", "appGroup": "Google", "scope": "team",
                                            "orgId": w.org, "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], A)
        await provider.batch_upsert_nodes([{"_key": u, "id": u, "userId": u, "orgId": w.org, "email": f"{u}@example.com", "isActive": True,
                                            "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for u in w.users], U)
        await provider.batch_create_edges([{"from_id": u, "from_collection": U, "to_id": w.conn, "to_collection": A, "type": "USER",
                                            "role": "READER", "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for u in w.users], P)
        await provider.batch_upsert_nodes([_record(w.shared, 0, w), _record(w.replaced, 1, w)], R)
    if not app_document:
        # raw AQL: the provider's delete_nodes would take the app's grants with it
        await provider.http_client.execute_aql(f"FOR d IN {A} FILTER d._key == @k REMOVE d IN {A}", {"k": w.conn})


async def write_batch(store: GraphDataStore, w: World, k: int) -> None:
    """Writer ``k``'s sync batch, in one transaction."""
    keys = _records_of(w, k)

    async def block(tx: Any) -> None:  # noqa: ANN401
        await tx.batch_upsert_nodes([_record(key, i, w) for i, key in enumerate(keys)], R)
        for i, key in enumerate(keys):
            await tx.replace_edges_to(key, R, [_grant(u, key) for u in _holders(w, k, i)], P)
        await tx.batch_create_edges([_grant(w.users[k % len(w.users)], w.shared)], P)
        await tx.replace_edges_to(w.replaced, R, [_grant(u, w.replaced) for u in replacing_pair(w, k)], P)
    with for_org(w.org, job="grant-writers"):
        await store.execute_in_transaction(block)


@dataclass
class Outcome:
    world: World
    failures: list[str]
    seconds: float
    grants: dict[str, list[str]]

    def replaced_by_one_writer(self) -> bool:
        return self.grants[self.world.replaced] in [sorted(replacing_pair(self.world, k)) for k in range(self.world.writers)]

    def comparable(self) -> list[list[str]]:
        """The grants of every record but the replaced one, the world's ids taken out (``normalised``)."""
        return normalised({r: h for r, h in self.grants.items() if r != self.world.replaced})


def _holder(edge: dict) -> str:
    return edge.get("from_id") or str(edge.get("_from", "")).split("/", 1)[-1]


async def final_grants(provider: Any, w: World) -> dict[str, list[str]]:  # noqa: ANN401
    with for_org(w.org, job="grant-writers"):
        return {r: sorted(_holder(e) for e in await provider.get_edges_to_node(f"{R}/{r}", P, raise_on_error=True)) for r in w.records}


async def run(provider: Any, writers: int, records_each: int, *, concurrent: bool) -> Outcome:  # noqa: ANN401
    """Seeds a fresh world and runs its writers all at once (``concurrent``) or one after the other."""
    w = await seed(provider, writers, records_each)
    try:
        store = GraphDataStore(logging.getLogger("grant-writers"), provider)
        t = time.perf_counter()
        if concurrent:
            done = await asyncio.gather(*(write_batch(store, w, k) for k in range(writers)), return_exceptions=True)
        else:
            done = []
            for k in range(writers):
                try:
                    await write_batch(store, w, k)
                    done.append(None)
                except Exception as e:      # recorded, as a concurrent failure is
                    done.append(e)
        seconds = time.perf_counter() - t
        failures = [f"{type(d).__name__}: {str(d)[:160]}" for d in done if isinstance(d, BaseException)]
        return Outcome(w, failures, seconds, await final_grants(provider, w))
    finally:
        await remove(provider, w)


async def remove(provider: Any, w: World) -> None:  # noqa: ANN401
    """Removes the world's grants and nodes."""
    with for_org(w.org, job="grant-writers"):
        for r in w.records:
            await provider.delete_edges_to(r, R, P)
        await provider.delete_edges_to(w.conn, A, P)
        await provider.delete_nodes(w.records, R)
        await provider.delete_nodes(w.users, U)
        await provider.delete_nodes([w.conn], A)
        await provider.delete_nodes([w.org], CollectionNames.ORGS.value)


def normalised(grants: dict[str, list[str]]) -> list[list[str]]:
    """The grants with the world's ids taken out, so two worlds' results compare: per record (in seed order), its holders' indexes."""
    return [sorted(h.split("-u", 1)[1].split("-", 1)[0] for h in holders) for _, holders in sorted(grants.items(), key=lambda kv: _order(kv[0]))]


def _order(record: str) -> tuple[int, int]:
    if "-w" not in record:
        return (1 << 30, 0)
    k, i = record.rsplit("-w", 1)[1].split("-r")
    return (int(k), int(i))
