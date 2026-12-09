"""Access-read timeout and org-isolation parity on PostgreSQL against a real database.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from app.core.db.errors import DbTimeout

from .test_access import APP, World, _org, rec
from .test_access import w as _access_world  # noqa: F401
from .test_grants import in_org

pytestmark = pytest.mark.integration


@pytest.fixture
def w(request: pytest.FixtureRequest) -> World:
    return request.getfixturevalue("_access_world")


async def _seed_access_world(w: World) -> tuple[str, str, str]:
    uid = "uid-u"
    rg_id = "rg-timeout"
    rec_id = "rec-timeout"
    vrid = "vr-timeout"

    await w.nodes("users", {"_key": "u", "userId": uid})
    await w.nodes(
        "apps",
        {
            "_key": APP,
            "type": "DRIVE",
            "isActive": True,
            "permissionModel": "RECORD_LEVEL",
            "vectorMembershipBackfilled": True,
        },
    )
    await w.nodes("recordGroups", {"_key": rg_id, "connectorId": APP, "groupName": "Root", "accessRule": "OPEN"})
    await w.nodes(
        "records",
        rec(
            rec_id,
            connectorId=APP,
            virtualRecordId=vrid,
            recordGroupId=rg_id,
            indexingStatus="COMPLETED",
        ),
    )
    await w.edge("userAppRelation", ("users", "u"), ("apps", APP))
    await w.edge("permission", ("users", "u"), ("recordGroups", rg_id), type="USER", role="READER")
    await w.child(("recordGroups", rg_id), ("records", rec_id))
    return uid, rg_id, vrid


async def test_access_reads_honor_positive_zero_and_cross_org_bounds_on_postgres(
    w: World, pg_db, monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid, rg_id, vrid = await _seed_access_world(w)

    ctx_none = await w.p.get_entity_access_context(uid, w.org)
    ctx_timed = await w.p.get_entity_access_context(uid, w.org, timeout=5.0)
    assert ctx_none is not None and ctx_timed == ctx_none
    assert ctx_timed["user_key"] == "u"
    assert rg_id in ctx_timed["record_group_ids"]

    kh_none = await w.p.get_knowledge_hub_access_context_v2("u", w.org)
    kh_timed = await w.p.get_knowledge_hub_access_context_v2("u", w.org, timeout=5.0)
    assert kh_timed == kh_none
    assert APP in kh_timed["gated_app_ids"]

    gated_none = await w.p.get_gated_apps("u", w.org)
    gated_timed = await w.p.get_gated_apps("u", w.org, timeout=5.0)
    assert [d.get("id") or d.get("_key") for d in gated_timed] == [
        d.get("id") or d.get("_key") for d in gated_none
    ]

    cont_none = await w.p.get_accessible_containers(uid, w.org)
    cont_timed = await w.p.get_accessible_containers(uid, w.org, timeout=5.0)
    assert cont_none.fallback_reason is None
    assert cont_timed == cont_none
    assert APP in cont_timed.app_ids

    vrid_none = await w.p.get_accessible_virtual_record_ids(uid, w.org, raise_on_error=True)
    vrid_timed = await w.p.get_accessible_virtual_record_ids(
        uid, w.org, raise_on_error=True, timeout=5.0,
    )
    assert vrid_timed == vrid_none == {vrid: "rec-timeout"}

    with pytest.raises(TimeoutError):
        await w.p.get_entity_access_context(uid, w.org, timeout=0)
    with pytest.raises(TimeoutError):
        await w.p.get_knowledge_hub_access_context_v2("u", w.org, timeout=0)
    with pytest.raises(TimeoutError):
        await w.p.get_gated_apps("u", w.org, timeout=0)
    with pytest.raises(TimeoutError):
        await w.p.get_accessible_virtual_record_ids(uid, w.org, raise_on_error=True, timeout=0)
    assert (await w.p.get_accessible_containers(uid, w.org, timeout=0)).fallback_reason == "query_failed"

    # Server-side statement_timeout enforcement on PostgreSQL (SQLSTATE 57014, never PoolTimeout).
    with pytest.raises(DbTimeout) as uow_timeout:
        async with pg_db.uow(timeout_ms=50) as tx:
            await tx.fetchval("SELECT pg_sleep(1)")
    assert getattr(uow_timeout.value.__cause__, "sqlstate", None) == "57014"

    # Provider-level positive timeout enforcement: let the initial identity lookup complete, then
    # inject a controlled stall in the later graph-access unit so PostgreSQL's statement_timeout
    # (SQLSTATE 57014) stops get_entity_access_context's access query.
    real_run = w.p._db.run
    run_calls = 0

    async def stalled_graph_unit_run(fn: object, *args: object, **kwargs: object) -> object:
        nonlocal run_calls
        run_calls += 1
        if run_calls == 2:
            async def stalled_fn(tx: object) -> object:
                await tx.fetchval("SELECT pg_sleep(2)")  # type: ignore[attr-defined]
                return await fn(tx)  # type: ignore[operator]

            return await real_run(stalled_fn, *args, **kwargs)
        return await real_run(fn, *args, **kwargs)

    monkeypatch.setattr(w.p._db, "run", stalled_graph_unit_run)
    try:
        with pytest.raises(DbTimeout) as ctx_timeout:
            await w.p.get_entity_access_context(uid, w.org, timeout=0.5)
    finally:
        monkeypatch.setattr(w.p._db, "run", real_run)
    assert run_calls == 2
    assert getattr(ctx_timeout.value.__cause__, "sqlstate", None) == "57014"

    # Missing / different org never leaks records or groups even with a valid timeout.
    other_org = _org()
    with in_org(other_org):
        assert await w.p.get_entity_access_context(uid, other_org, timeout=5.0) is None
        assert await w.p.get_gated_apps("u", other_org, timeout=5.0) == []
        assert await w.p.get_accessible_virtual_record_ids(uid, other_org, timeout=5.0) == {}
        other_cont = await w.p.get_accessible_containers(uid, other_org, timeout=5.0)
        assert other_cont.fallback_reason == "user_not_found"
        assert other_cont.app_ids == frozenset()
