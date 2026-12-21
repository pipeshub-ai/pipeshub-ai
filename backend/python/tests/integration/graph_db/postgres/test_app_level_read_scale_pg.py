"""The search access list of one large APP_LEVEL connector on PostgreSQL: the world of ``tests/permissions/test_app_level_read_scale.py``
(``APP_READ_SCALE_RECORDS`` records, every record a member or one in ``APP_READ_SCALE_NONMEMBER_EVERY`` filed under a group of the app),
read live and pinned to 50 virtual record ids. Hard gate: exactly the expected ``virtualRecordId -> recordId`` map, every record (the 50 pinned ones when pinned). Wall times are reported, never gated."""

from __future__ import annotations

import time

import pytest

from app.core.org_context import OrgContext, bind
from tests.permissions.graph import Namespace
from tests.permissions.test_app_level_read_scale import (
    MIXES,
    RECORDS,
    RUNS,
    expected_ids,
    pinned_indexes,
    report,
    scale_world,
)

from .test_conformance import PgLayer, _hex

pytestmark = [pytest.mark.integration, pytest.mark.perf, pytest.mark.timeout(1800)]


@pytest.mark.parametrize("mix", list(MIXES))
async def test_app_level_reads_return_every_record_pg(pg_provider, pg_db, mix) -> None:
    layer = PgLayer(pg_provider, pg_db)
    world = scale_world(RECORDS, MIXES[mix])
    t0 = time.perf_counter()
    await layer.preload([world])
    report({"store": "postgres", "n": RECORDS, "mix": mix, "read": "load", "s": round(time.perf_counter() - t0, 3), "ids": RECORDS})
    try:
        ns = Namespace(layer._prefix[world])
        org = _hex(ns.org)
        live, pinned = expected_ids(ns, range(RECORDS)), expected_ids(ns, pinned_indexes(RECORDS))
        with bind(OrgContext(org, None, "job", "job:test", "t")):
            for name, kw, expected in (("live", {}, live), ("pinned", {"virtual_record_ids": list(pinned)}, pinned)):
                for run in range(RUNS):
                    t = time.perf_counter()
                    got = await pg_provider.get_accessible_virtual_record_ids(ns.id("u"), org, raise_on_error=True, **kw)
                    report({"store": "postgres", "n": RECORDS, "mix": mix, "read": name, "run": run,
                            "s": round(time.perf_counter() - t, 3), "ids": len(got)})
                    assert len(got) == len(expected), f"postgres {mix} {name} run {run}: {len(got)} ids, expected {len(expected)}"
                    assert dict(got) == expected, f"postgres {mix} {name} run {run}: the answer is not the expected records"
    finally:
        await layer.release([world])
