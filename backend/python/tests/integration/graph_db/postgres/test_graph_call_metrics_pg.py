"""Graph call metrics on the PostgreSQL provider: every statement of a unit of work is a sample in the same shape as the other
backends', named after the provider method (and the statement's site), with no server time (the driver gives none) and the row count.

Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

import uuid

import pytest

from app.utils import graph_call_metrics as gcm
from tests.support.graph_call_overhead import clean_graph_metrics  # noqa: F401 (a fixture)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh(clean_graph_metrics: None) -> None:  # noqa: F811
    """Empty registry, nothing bound."""


async def test_provider_statements_are_samples_with_the_common_shape(pg_provider, org_ctx) -> None:  # T8
    org = uuid.uuid4().hex[:24]
    seen: list[gcm.GraphCallSample] = []
    gcm.add_listener(seen.append)
    try:
        with org_ctx(org):
            assert await pg_provider.batch_upsert_nodes([{"_key": "m1", "name": "one"}], "things")
            seen.clear()
            got = await pg_provider.get_document("m1", "things")
    finally:
        gcm.remove_listener(seen.append)
    assert got["_key"] == "m1"
    assert seen, "the read ran no measured statement"
    for sample in seen:
        assert sample.backend == "postgres" and sample.server_ms is None and sample.error is None
        assert sample.wall_ms > 0 and sample.client_ms == pytest.approx(sample.wall_ms)
    assert any("get_document" in s.statement for s in seen), [s.statement for s in seen]
    assert not any("m1" in repr(s) for s in seen)  # no parameter value


async def test_off_records_nothing(pg_provider, org_ctx, monkeypatch) -> None:  # T7
    monkeypatch.setenv("GRAPH_CALL_METRICS", "off")
    gcm.reset()  # the fixtures' own statements ran before the switch
    with org_ctx(uuid.uuid4().hex[:24]):
        assert await pg_provider.get_document("none", "things") is None
    assert gcm.snapshot()["calls"] == 0
