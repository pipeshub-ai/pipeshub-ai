"""Two operating-system processes sharing one coordination store, one refused-mark graph and one fake vector store.

Process 1 (the test) is a first-index run: it seeds the refused mark, opens a token and writes points at membership ``A``. Process 2
(a spawned child, started with the same environment) then applies membership changes through the real ``sync_vector_membership``, some
of which fail or are refused after their bump. The test then runs process 1's resync with its expectation and checks that it never
skips when it must not, and that every point ends at what the graph says.

The graph, the point map and the mark live in a ``multiprocessing.Manager`` so both processes see them; the point map has a per-call
delay so the interleavings are real."""
# ruff: noqa: ANN401
from __future__ import annotations

import asyncio
import multiprocessing as mp
import os
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from app.core import org_context
from app.services.vector_db import membership as membership_mod
from app.services.vector_db import membership_seq as seq
from app.services.vector_db.membership import (
    BoundMembership,
    resolve_virtual_record_state,
    sync_vector_membership,
)

ORG = "org-two-process"
RECORD = "rec-two-process"
COLL = "records"


@dataclass(frozen=True)
class Step:
    """One membership change the child applies."""

    connector: str                  # the connector the graph names from now on
    fail_after_bump: bool = False   # the vector write raises after the sync's bump went out
    refuse_bump: bool = False       # the coordination store refuses the bump (the refused mark is written)
    bumps_off: bool = False         # a process older than the bumps: it never bumps
    skip_on: bool = False
    mark_fails: bool = False        # the graph refuses the refused-mark write too


class SharedGraph:
    """One record of one connector (the connector named in the shared dict), and the refused mark."""

    def __init__(self, shared: Any) -> None:
        self.shared = shared
        self.mark_fails = False

    def _record(self) -> dict[str, Any]:
        c = self.shared["connector"]
        return {"_key": RECORD, "orgId": ORG, "connectorId": c, "connectorName": "GOOGLE_DRIVE", "recordGroupId": f"rg-{c}"}

    async def get_document(self, key: str, collection: str, *a: Any, **k: Any) -> dict[str, Any] | None:
        if collection == "syncPoints":
            return self.shared.get("mark_doc")
        return self._record() if key == RECORD else None

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str, *a: Any, **k: Any) -> bool:
        if self.mark_fails:
            return False
        self.shared["mark_doc"] = dict(nodes[0])
        return True

    async def get_records_by_virtual_record_id(self, *a: Any, **k: Any) -> list[str]:
        return [RECORD]

    async def get_edges_from_node(self, *a: Any, **k: Any) -> list:
        return []


class SharedVectorStore:
    """Points in a Manager dict; ``set_payload`` rewrites the membership of the matching points after a delay."""

    def __init__(self, points: Any, *, delay: float = 0.02, fail: bool = False) -> None:
        self.points, self.delay, self.fail, self.writes = points, delay, fail, 0

    async def filter_collection(self, **kw: Any) -> dict[str, Any]:
        return dict(kw)

    async def set_payload(self, name: str, payload: dict[str, Any], flt: Any, refresh: bool = False) -> None:
        await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("the vector store failed after the bump")
        self.writes += 1
        for pid in list(self.points.keys()):
            point = dict(self.points[pid])
            point.update({k: list(v) for k, v in payload.items() if k == "connectorIds"})
            self.points[pid] = point


class Locator:
    def collections_for_records(self, records: Any) -> list[str]:
        return [COLL]

    async def all_collections(self, *, fresh: bool = False, strict: bool = False) -> list[str]:
        return [COLL]


def _bind_org() -> None:
    org_context.push(org_context.OrgContext(ORG, None, "job", "job:test", "-"))


async def _child(redis: tuple[str, int] | None, shared: Any, points: Any, steps: list[Step], vrid: str, gate: Any) -> None:
    # the barrier: process 2 starts its changes only when process 1 says so, and says when it is done
    await asyncio.to_thread(gate[0].wait, 120)
    _bind_org()
    if redis is not None:
        seq.set_redis_config_source(SimpleNamespace(get_redis_config=_redis_config(redis)))
    graph = SharedGraph(shared)
    seq.set_refused_mark_writer(graph)  # type: ignore[arg-type]
    for step in steps:
        shared["connector"] = step.connector
        graph.mark_fails = step.mark_fails
        os.environ[seq.ENV_RESYNC_SKIP] = "on" if step.skip_on else "off"
        vdb = SharedVectorStore(points, fail=step.fail_after_bump)
        real = seq.membership_seq()
        if step.refuse_bump:
            seq.membership_seq = lambda real=real: _RefusingBumps(real)  # type: ignore[assignment,misc]
        if step.bumps_off:
            seq.bump_before_write = _no_bump  # type: ignore[assignment]
        try:
            await sync_vector_membership(vdb, Locator(), graph, vrid, _Quiet())
        except RuntimeError:
            pass
        finally:
            seq.membership_seq = _real_membership_seq  # type: ignore[assignment]
    gate[1].set()


def _redis_config(redis: tuple[str, int]) -> Any:
    async def get(*, raise_on_error: bool = False) -> SimpleNamespace:
        return SimpleNamespace(host=redis[0], port=redis[1])

    return get


_real_membership_seq = seq.membership_seq


class _RefusingBumps:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def bump(self, vrids: Any) -> None:
        raise ConnectionError("the store refuses writes")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _Quiet:
    def __getattr__(self, name: str) -> Any:
        return lambda *a, **k: None


class _NoBump:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *a: object) -> None:
        return None


def _no_bump(vrids: Any, *, orgs: Any = None) -> _NoBump:
    return _NoBump()


def child_main(redis: tuple[str, int] | None, shared: Any, points: Any, steps: list[Step], vrid: str, gate: Any) -> None:
    try:
        asyncio.run(_child(redis, shared, points, steps, vrid, gate))
    finally:
        gate[1].set()   # whatever happened, process 1 is not left waiting (its exit code says what did)


class TwoProcessWorld:
    """Process 1's side, plus the spawn of process 2."""

    def __init__(self, redis: tuple[str, int] | None) -> None:
        self.redis = redis
        self.vrid = f"vr-two-process-{uuid.uuid4().hex[:10]}"   # a key of its own: the store outlives a test
        self.manager = mp.get_context("spawn").Manager()
        self.shared = self.manager.dict({"connector": "A", "mark_doc": None})
        self.points = self.manager.dict()
        self.release = self.manager.Event()   # process 1 -> process 2: start your changes
        self.done = self.manager.Event()      # process 2 -> process 1: finished
        self._proc: Any = None
        self.graph = SharedGraph(self.shared)

    def close(self) -> None:
        self.manager.shutdown()

    async def first_index_run(self) -> BoundMembership:
        """Process 1 at the mint and after its write: seeds the mark, opens the token, binds membership A."""
        _bind_org()
        if self.redis is not None:
            seq.set_redis_config_source(SimpleNamespace(get_redis_config=_redis_config(self.redis)))
        seq.set_refused_mark_writer(self.graph)  # type: ignore[arg-type]
        os.environ[seq.ENV_RESYNC_SKIP] = "on"
        held = await seq.open_first_index_token(self.vrid)
        assert held is not None, "process 1 could not open its token"
        state = await resolve_virtual_record_state(self.graph, self.vrid, org_id=ORG)
        return BoundMembership(self.vrid, ORG, tuple(state.connector_ids), tuple(state.record_group_ids), tuple(state.root_record_group_ids),
                               state.complete, state.roots_resolved, None, held[0], held[1])

    def start_other(self, steps: list[Step]) -> None:
        """Spawn process 2. It waits for ``release`` before it touches anything."""
        ctx = mp.get_context("spawn")
        self._proc = ctx.Process(target=child_main, args=(self.redis, self.shared, self.points, steps, self.vrid, (self.release, self.done)))
        self._proc.start()

    def release_other(self) -> None:
        self.release.set()

    def wait_other(self) -> None:
        assert self.done.wait(60), "process 2 did not finish"
        self._proc.join(60)
        assert self._proc.exitcode == 0, f"process 2 exited {self._proc.exitcode}"

    def other_process(self, steps: list[Step]) -> None:
        """Process 2 runs its changes to completion now (no overlap with process 1's writes)."""
        self.start_other(steps)
        self.release_other()
        self.wait_other()

    async def write_points(self, first: int, last: int, membership: tuple[str, ...], *, delay: float = 0.05) -> None:
        """Process 1 writes points ``first..last-1`` one at a time with the membership it bound, slowly, so process 2's work lands between them."""
        for i in range(first, last):
            await asyncio.sleep(delay)
            self.points[f"p{i}"] = {"connectorIds": list(membership)}

    async def resync(self, expected: BoundMembership | None, *, skip_on: bool = True) -> SharedVectorStore:
        os.environ[seq.ENV_RESYNC_SKIP] = "on" if skip_on else "off"
        vdb = SharedVectorStore(self.points)
        await sync_vector_membership(vdb, Locator(), self.graph, self.vrid, _Quiet(), expected=expected, written_collection=COLL)
        return vdb

    def memberships(self) -> set[tuple[str, ...]]:
        return {tuple(p["connectorIds"]) for p in self.points.values()}

__all__ = ["COLL", "ORG", "Step", "TwoProcessWorld", "membership_mod"]
