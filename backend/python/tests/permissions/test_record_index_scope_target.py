# ruff: noqa: ANN401
"""`RecordIndexScope`: the record index as a target of the scope jobs. Per record, only documents that exist, under ``scopeFence``, read back,
and anything left wrong ends on the stale marker or raises: never a stamp the graph does not give."""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.record_index.scope_target import (
    MAX_MOVES,
    RecordIndexScope,
    RecordIndexScopeIncomplete,
)
from app.services.permissions.scope_fields import SCOPE_FENCE_FIELD, ScopeFields
from app.services.vector_db.scope_rewrite import ScopeRewriteJob

from .rewrite_kit import Env
from .scenario import WorldStore
from .stamp_world import ORG
from .test_record_index_parity import IndexedMemoryVectorDB

W = WorldStore()
APP = "w:app"


class Moved(Exception):
    pass


async def env_and_records() -> tuple[Env, Any, list[str]]:
    env = await Env.make(W.world("golden/confluence_hr"), IndexedMemoryVectorDB())
    return env, env.vdb.index, sorted(r for recs in env.loaded.records.values() for r in recs)


async def no_guard() -> Any:
    async def guard() -> None:
        return None

    return guard


async def test_the_back_fill_stamped_every_document_as_the_projector_does_per_record() -> None:
    env, index, records = await env_and_records()
    target = RecordIndexScope(env.graph, index)
    want = await target._project(ORG, records)
    held = await index.read_scope(ORG, records)
    assert set(held) == set(records)
    assert all(ScopeFields.from_payload(held[r]) == ScopeFields.from_payload(want[r]) for r in records)


async def test_a_record_with_no_document_gets_none_and_an_index_never_made_is_left_alone() -> None:
    env, index, records = await env_and_records()
    await index.delete(ORG, records[:1])
    count = await RecordIndexScope(env.graph, index).stamp(ORG, APP, records, no_guard)
    assert count.written == len(records) - 1 and records[0] not in await index.read_scope(ORG, records)
    index.made = False
    writes = index.writes
    assert (await RecordIndexScope(env.graph, index).stamp(ORG, APP, records, no_guard)).written == 0 and index.writes == writes


async def test_a_document_a_later_writer_holds_with_other_fields_ends_on_the_stale_marker_not_on_its_old_stamp() -> None:
    env, index, records = await env_and_records()
    doc = index.docs[(ORG, records[0])]
    doc.update({"scopeStamp": "override", "aclScope": ["someone-else"], SCOPE_FENCE_FIELD: 2**52})      # a fence no round reaches
    count = await RecordIndexScope(env.graph, index).stamp(ORG, APP, records[:1], no_guard)
    assert count.stale == 1 and ScopeFields.from_payload(index.docs[(ORG, records[0])]) == ScopeFields.stale()


async def test_a_connector_that_keeps_changing_costs_no_round_until_the_moves_run_out() -> None:
    env, index, records = await env_and_records()
    calls = {"n": 0}

    async def begin() -> Any:
        async def guard() -> None:
            calls["n"] += 1
            if calls["n"] <= 2:
                raise Moved
        return guard

    assert (await RecordIndexScope(env.graph, index).stamp(ORG, APP, records[:3], begin, moved=Moved)).written == 3

    async def always_moving() -> Any:
        async def guard() -> None:
            raise Moved
        return guard

    count = await RecordIndexScope(env.graph, index).stamp(ORG, APP, records[:3], always_moving, moved=Moved)
    assert count.stale == 3 and count.written == 0      # given up after MAX_MOVES: marked, never left on a stamp read before the change
    assert MAX_MOVES >= 2


async def test_a_scope_read_that_fails_leaves_the_document_stale_until_a_read_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both reads of a round fail and fall back to the same legacy part: that agreement says nothing of the record's scope, so the
    document ends on the stale marker, counted stale (its root stays pending), and the next stamp after the graph recovers writes it."""
    from app.modules.record_index import access as access_module

    env, index, records = await env_and_records()
    target = RecordIndexScope(env.graph, index)
    want = await target._project(ORG, records)
    real = access_module.ScopeProjector.project

    async def unreadable(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("graph down")

    monkeypatch.setattr(access_module.ScopeProjector, "project", unreadable)
    failed = await target.stamp(ORG, APP, records, no_guard)
    assert failed.stale > 0 and failed.written + failed.stale == len(records)
    stale = [r for r in records if ScopeFields.from_payload(index.docs[(ORG, r)]) == ScopeFields.stale()]
    assert len(stale) == failed.stale

    monkeypatch.setattr(access_module.ScopeProjector, "project", real)
    recovered = await target.stamp(ORG, APP, stale, no_guard)
    assert recovered.written == len(stale) and recovered.stale == 0
    assert all(ScopeFields.from_payload(index.docs[(ORG, r)]) == ScopeFields.from_payload(want[r]) for r in stale)


async def test_a_job_that_lost_the_connector_leaves_the_stale_marker_to_its_successor() -> None:
    """The moves ran out, and by the time the job would mark what is left the guard says the connector is no longer its: the
    unfenced marker is not written over what a successor stamped."""
    env, index, records = await env_and_records()
    before = dict(index.docs[(ORG, records[0])])
    calls = {"n": 0}

    async def begin() -> Any:
        async def guard() -> None:
            calls["n"] += 1
            if calls["n"] <= MAX_MOVES + 1:
                raise Moved
            raise PermissionError("lease lost")
        return guard

    with pytest.raises(PermissionError):
        await RecordIndexScope(env.graph, index).stamp(ORG, APP, records[:1], begin, moved=Moved)
    assert index.docs[(ORG, records[0])] == before


async def test_a_stamp_a_successor_lands_after_the_last_read_is_not_overwritten_by_the_stale_marker() -> None:
    """The guard passed, then the lease ran out and a successor stamped the document before the marker went out. The marker is conditional
    on the document as this job last read it, so the successor's stamp stays, and it is not counted stale here."""
    env, index, records = await env_and_records()
    rid = records[0]
    target = RecordIndexScope(env.graph, index)
    want = (await target._project(ORG, [rid]))[rid]
    index.docs[(ORG, rid)].update({"scopeStamp": "override", "aclScope": ["someone-else"]})

    async def always_moving() -> Any:
        async def guard() -> None:
            raise Moved
        return guard

    async def successor_stamps() -> None:
        index.before_write = None
        await index.write_scope(ORG, {rid: want}, fence=2**52)

    index.before_write = successor_stamps
    count = await target.stamp(ORG, APP, [rid], always_moving, moved=Moved)
    assert ScopeFields.from_payload(index.docs[(ORG, rid)]) == ScopeFields.from_payload(want)
    assert count.stale == 0


async def test_a_stale_marker_that_does_not_land_raises() -> None:
    env, index, records = await env_and_records()
    real = index.write_scope

    async def refuses_unfenced(org: str, payloads: Any, *, fence: Any, unchanged: Any = None) -> Any:
        if fence is None:
            return await real(org, {}, fence=None, unchanged=unchanged)
        return await real(org, {r: {**p, "aclScope": ["wrong"]} for r, p in payloads.items()}, fence=fence)

    index.write_scope = refuses_unfenced
    with pytest.raises(RecordIndexScopeIncomplete):
        await RecordIndexScope(env.graph, index).stamp(ORG, APP, records[:1], no_guard)


async def test_every_job_built_on_a_store_with_a_record_index_covers_it() -> None:
    env, index, _ = await env_and_records()
    job = ScopeRewriteJob(env.graph, env.vdb, env.loaded.locator)
    assert job._index is not None and job._index._index is index
    plain = ScopeRewriteJob(env.graph, type("NoIndex", (), {"record_index": lambda self: None})(), env.loaded.locator)
    assert plain._index is None
