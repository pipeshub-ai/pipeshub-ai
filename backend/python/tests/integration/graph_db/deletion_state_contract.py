"""The GitLab deleted-item check's state document on every graph store.

The state is three scalar properties (``v``, ``rev`` and the JSON text ``s``) because Neo4j cannot store a map or a
list with nulls as a property, and ArangoDB and Neo4j drop a property set to null. Used by the Neo4j and ArangoDB
cases in ``test_gitlab_deletion_state_real_backends.py`` and the PostgreSQL case in ``postgres/test_gitlab_deletion_state.py``.
Call inside the org's context, through the real ``SyncPoint`` and ``GraphDataStore``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.sources.gitlab.deletion_state import (
    DeletionStateStore,
    default_state,
)

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

SYNC_POINTS = "syncPoints"
NOW = 1_800_000_000_000


def _store(provider: IGraphDBProvider, org: str, connector: str) -> tuple[DeletionStateStore, str]:
    sp = SyncPoint(connector, org, SyncDataPointType.RECORDS, GraphDataStore(logging.getLogger("deletion-state-it"), provider))
    key = generate_record_sync_point_key("gitlab", "42-work-items-deletion-check", "")
    return DeletionStateStore(sp, key, lambda: NOW), f"{org}/{connector}/records/{key}"


async def remove_state(provider: IGraphDBProvider, org: str, connector: str) -> None:
    """Take the document away (the stores outlive a test)."""
    await provider.remove_sync_point(_store(provider, org, connector)[1], SYNC_POINTS)


def _big_state() -> dict:
    """Every kind of value the state holds, nested lists included, near the size limit."""
    return {**default_state(), "dcur": 4201, "rcur": "eyJjcmVhdGVkX2F0IjoiMjAyNi0wMS0wMiBcdTAwZTkifQ==", "rfb": 7, "passes": 12, "d_start": NOW, "r_start": NOW, "rpasses": 11,
            "gap": 5, "cr": [-1, 1_700_000_000_000], "retry": list(range(5000, 5200)), "confirm": [[4301, NOW], [4302, NOW]],
            "bad": [[4201, 2], [4301, 1]], "last": NOW}


async def assert_the_state_round_trips_and_compare_and_set_holds(provider: IGraphDBProvider, org: str, connector: str) -> None:
    store, full = _store(provider, org, connector)

    # No document: fresh, no rev.
    first = await store.load()
    assert (first.exists, first.fresh, first.rev) == (False, True, None)

    # Written, the document is three scalars; nothing nested reaches the store.
    state = _big_state()
    saved = await store.save(first, state)
    assert saved is not None and saved.rev == 1
    raw = await provider.get_sync_point(full, SYNC_POINTS)
    assert raw["v"] == 2 and raw["rev"] == 1 and isinstance(raw["s"], str) and raw["keepOnFullSync"] is True, raw
    assert not any(isinstance(raw[k], (dict, list)) for k in ("v", "rev", "s", "keepOnFullSync"))

    # Read back, equal to what was written (v2_at is stamped by the write).
    loaded = await store.load()
    assert (loaded.exists, loaded.fresh, loaded.rev) == (True, False, 1)
    assert {**loaded.s, "v2_at": 0} == {**state, "v2_at": 0}

    # A key the document lacks reads as its default.
    await provider.upsert_sync_point(full, {"s": '{"dcur": 9, "v2_at": %d}' % NOW}, SYNC_POINTS)
    sparse = (await store.load()).s
    assert sparse["dcur"] == 9 and sparse["retry"] == [] and sparse["cr"] == [-1, -1] and sparse["rcur"] == ""

    # The provider's compare-and-set: a stale rev loses and changes nothing; the current rev wins.
    assert await provider.update_sync_point_if(full, {"rev": 99}, {"rev": 100, "s": "x"}, SYNC_POINTS) is False
    assert (await provider.get_sync_point(full, SYNC_POINTS))["rev"] == 1
    current = await store.load()
    assert await provider.update_sync_point_if(full, {"rev": current.rev}, {"rev": 2, "s": current_s(sparse)}, SYNC_POINTS) is True

    # A writer that lost reads again, merges and writes: nothing either recorded is lost.
    a, b = await store.load(), await store.load()
    assert a.rev == b.rev == 2
    assert await store.save(a, {**a.s, "retry": [1], "bad": [[10, 1]], "last": NOW}) is not None
    merged = await store.save(b, {**b.s, "retry": [2], "bad": [[20, 1]], "last": NOW + 1})
    assert merged is not None and merged.rev == 4
    final = (await store.load()).s
    assert final["retry"] == [1, 2] and final["bad"] == [[10, 1], [20, 1]]


async def assert_one_of_many_writers_from_one_rev_wins(provider: IGraphDBProvider, org: str, connector: str) -> None:
    """Eight writers expecting the same ``rev`` at once: exactly one applies, the rest are refused."""
    store, full = _store(provider, org, connector)
    await store.save(await store.load(), _big_state())
    wins = await asyncio.gather(*(
        provider.update_sync_point_if(full, {"rev": 1}, {"rev": 2, "s": f'{{"dcur": {i}, "v2_at": {NOW}}}'}, SYNC_POINTS)
        for i in range(8)))
    assert sum(wins) == 1, wins
    assert (await provider.get_sync_point(full, SYNC_POINTS))["rev"] == 2


def current_s(state: dict) -> str:
    import json

    return json.dumps({**state, "v2_at": NOW})


async def assert_an_old_build_document_is_upgraded_in_place(provider: IGraphDBProvider, org: str, connector: str) -> None:
    """The first build's document (``total``, ``checked_at``, ``sweep_pending``) has no ``rev``: it reads as fresh,
    the first write takes it over with a compare-and-set on the missing ``rev``, and its fields are gone."""
    store, full = _store(provider, org, connector)
    await provider.upsert_sync_point(full, {"orgId": org, "connectorId": connector, "total": 12, "checked_at": 5, "sweep_pending": False},
                                     SYNC_POINTS)
    loaded = await store.load()
    assert (loaded.exists, loaded.fresh, loaded.rev) == (True, True, None)

    saved = await store.save(loaded, {**default_state(), "dcur": 3})

    assert saved is not None and saved.rev == 1
    raw = await provider.get_sync_point(full, SYNC_POINTS)
    assert raw["v"] == 2 and raw["rev"] == 1
    assert not {"total", "checked_at", "sweep_pending"} & set(raw), raw
    assert (await store.load()).s["dcur"] == 3


async def assert_a_missing_document_is_never_created_again(provider: IGraphDBProvider, org: str, connector: str) -> None:
    """Removing the project or switching its feature off deletes the document. A run that read it before then, and writes after, must not bring it back:
    ``save`` returns ``None``, and the provider's compare-and-set on a missing point writes nothing for any expectation."""
    store, full = _store(provider, org, connector)
    saved = await store.save(await store.load(), {**default_state(), "dcur": 5})
    assert saved is not None and saved.rev == 1
    loaded = await store.load()
    await remove_state(provider, org, connector)

    assert await store.save(loaded, {**loaded.s, "dcur": 9}) is None
    assert not await provider.get_sync_point(full, SYNC_POINTS)
    assert await provider.update_sync_point_if(full, {"rev": None}, {"rev": 1, "s": "{}"}, SYNC_POINTS) is False
    assert await provider.update_sync_point_if(full, {}, {"rev": 1, "s": "{}"}, SYNC_POINTS) is False
    assert not await provider.get_sync_point(full, SYNC_POINTS)


async def assert_two_runs_taking_over_one_old_document_keep_both_writes(
    provider: IGraphDBProvider, org: str, connector: str, tries: int = 10,
) -> None:
    """Two runs read an older build's document (no ``rev``, fresh) and save at once. The takeover is a compare-and-set
    on the missing ``rev``, so the loser re-reads and merges: both runs' entries survive. A blind first write loses one."""
    for n in range(tries):
        a, full = _store(provider, org, f"{connector}-{n}")
        b, _ = _store(provider, org, f"{connector}-{n}")
        try:
            await provider.upsert_sync_point(full, {"orgId": org, "connectorId": f"{connector}-{n}", "total": 12, "checked_at": 5,
                                                    "sweep_pending": False}, SYNC_POINTS)
            la, lb = await a.load(), await b.load()
            assert la.fresh and la.rev is None and lb.rev is None
            await asyncio.gather(a.save(la, {**la.s, "retry": [1], "last": NOW}), b.save(lb, {**lb.s, "retry": [2], "last": NOW + 1}))
            assert (await a.load()).s["retry"] == [1, 2], f"try {n}: a write was lost"
        finally:
            await remove_state(provider, org, f"{connector}-{n}")


async def assert_a_full_sync_keeps_the_state(provider: IGraphDBProvider, org: str, connector: str) -> None:
    """A full sync's prep deletes the connector's sync points but keeps the check's state (``keepOnFullSync``): a first
    404 waiting in ``confirm`` must outlive it. A point without the flag is deleted, as before."""
    store, full = _store(provider, org, connector)
    sp = SyncPoint(connector, org, SyncDataPointType.RECORDS, GraphDataStore(logging.getLogger("deletion-state-it"), provider))
    other = generate_record_sync_point_key("gitlab", "42-work-items", "")
    await sp.update_sync_point(other, {"last_sync_time": NOW})
    assert await store.save(await store.load(), {**default_state(), "confirm": [[7, NOW]], "dcur": 70}) is not None

    _deleted, ok = await provider.delete_sync_points_by_connector_id(connector)

    assert ok
    kept = await store.load()
    assert kept.exists and not kept.fresh and kept.s["confirm"] == [[7, NOW]] and kept.s["dcur"] == 70
    assert not await sp.read_sync_point(other)
