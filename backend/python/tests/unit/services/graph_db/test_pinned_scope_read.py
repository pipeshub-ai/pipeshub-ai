"""``get_accessible_virtual_record_ids(..., virtual_record_ids=...)``: a warm accessible-records cache answers it cut to the ids, a cold
one is read for those ids alone and never written, and an empty pin reads nothing. The answer itself is held to the whole read on real stores
(``tests/permissions/test_pinned_scope.py``, ``tests/integration/graph_db/postgres/test_pinned_scope_pg.py``)."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.unit.services.cache.test_accessible_records_cache import FakeRedis
from tests.unit.services.graph_db.test_accessible_records_provider_routing import (
    APP_LEVEL_CONNECTOR,
    KB_APP,
    ORG,
    RECORD_LEVEL_CONNECTOR,
    USER,
    RecordingCache,
    _provider,
)

PINNED = ["v-2", "v-1", "v-1", ""]
WANTED = ["v-1", "v-2"]


class PeekingCache(RecordingCache):
    """``RecordingCache`` with the read-only peeks, which log ("peek", ...) and never fill."""

    async def peek_kb(self, org_id, kb_id) -> dict[str, str] | None:
        self.routes.append(("peek", "kb", kb_id))
        return self.store.get(f"kb:{org_id}:{kb_id}")

    async def peek_app_connector(self, org_id, connector_id) -> dict[str, str] | None:
        self.routes.append(("peek", "capp", connector_id))
        return self.store.get(f"capp:{org_id}:{connector_id}")

    async def peek_user_connector(self, org_id, connector_id, user_id) -> dict[str, str] | None:
        self.routes.append(("peek", "cusr", connector_id))
        return self.store.get(f"cusr:{org_id}:{connector_id}:{user_id}")


WHOLE = {"conn-app": {"v-1": "r-conn-app", "v-3": "r-3"}, "conn-rec": {"v-1": "r-conn-rec", "v-4": "r-4"}, "kb-1": {"v-2": "r-kb", "v-5": "r-5"}}


def _world(cache: RecordingCache | None):  # noqa: ANN202
    """Every source's whole map is ``WHOLE``; a pinned loader answers it cut to the pinned ids."""
    provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, RECORD_LEVEL_CONNECTOR, KB_APP])

    def cut(whole: dict[str, str], pinned: list[str] | None) -> dict[str, str]:
        return dict(whole) if pinned is None else {v: whole[v] for v in pinned if v in whole}
    provider._get_virtual_ids_for_connector = AsyncMock(side_effect=lambda *a, **kw: cut(WHOLE[a[2]], kw.get("virtual_record_ids")))
    provider._get_kb_virtual_ids_for_kb = AsyncMock(side_effect=lambda kb, pinned=None: cut(WHOLE[kb], pinned))
    provider._get_kb_virtual_ids = AsyncMock(side_effect=lambda *a, **kw: cut(WHOLE["kb-1"], kw.get("virtual_record_ids")))
    provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])
    return provider


def _record_reads(provider) -> int:
    return sum(m.await_count for m in (provider._get_virtual_ids_for_connector, provider._get_kb_virtual_ids_for_kb, provider._get_kb_virtual_ids))


EXPECTED = {"v-1": "r-conn-app", "v-2": "r-kb"}      # the smallest record id of a vrid two connectors hold


async def test_a_warm_cache_answers_a_pinned_read_without_reading_records_and_is_left_as_it_was() -> None:
    cache = PeekingCache()
    provider = _world(cache)
    whole = await provider.get_accessible_virtual_record_ids(USER, ORG)
    stored = {k: dict(v) for k, v in cache.store.items()}
    reads = _record_reads(provider)
    cache.routes.clear()

    got = await provider.get_accessible_virtual_record_ids(USER, ORG, virtual_record_ids=PINNED)

    assert got == {v: whole[v] for v in WANTED if v in whole} == EXPECTED
    # the one read is the app-level connector's, which is never cached: read live for the pinned ids
    assert _record_reads(provider) == reads + 1
    last = provider._get_virtual_ids_for_connector.await_args
    assert last.args[2] == "conn-app" and last.kwargs["virtual_record_ids"] == WANTED
    assert {r[0] for r in cache.routes} == {"peek"} and cache.store == stored


async def test_a_cold_cache_reads_what_would_fill_it_for_the_pinned_ids_and_stays_empty() -> None:
    cache = PeekingCache()
    provider = _world(cache)

    got = await provider.get_accessible_virtual_record_ids(USER, ORG, virtual_record_ids=PINNED)

    assert got == EXPECTED
    assert cache.store == {} and {r[0] for r in cache.routes} == {"peek"}
    assert {c.args[2]: c.kwargs["virtual_record_ids"] for c in provider._get_virtual_ids_for_connector.await_args_list} == {
        "conn-app": WANTED, "conn-rec": WANTED}
    provider._get_kb_virtual_ids_for_kb.assert_awaited_once_with("kb-1", WANTED)
    # The pinned read answers what the unpinned one then fills the cache with.
    assert await provider.get_accessible_virtual_record_ids(USER, ORG) is not None
    assert {v: m for v, m in (await provider.get_accessible_virtual_record_ids(USER, ORG)).items() if v in WANTED} == got


def _conn_app_fails(answer):  # noqa: ANN202
    """The read of conn-app fails; every other read answers as ``answer``."""
    async def read(*a: object, **kw: object) -> dict[str, str]:
        if a[2] == "conn-app":
            raise RuntimeError("graph down")
        return answer(*a, **kw)
    return read


async def test_a_failed_pinned_whole_app_read_is_never_answered_by_the_walk() -> None:
    """The walk leaves out a record that only belongs to an app that opens everything: a failed whole-app read raises (strict) or the app
    contributes nothing, never the walk's partial answer."""
    for strict in (True, False):
        provider = _world(PeekingCache())
        provider._get_virtual_ids_for_connector = walked = AsyncMock(side_effect=_conn_app_fails(provider._get_virtual_ids_for_connector.side_effect))
        if strict:
            with pytest.raises(RuntimeError):
                await provider.get_accessible_virtual_record_ids(USER, ORG, raise_on_error=True, virtual_record_ids=PINNED)
        else:
            got = await provider.get_accessible_virtual_record_ids(USER, ORG, virtual_record_ids=PINNED)
            assert got == {"v-1": "r-conn-rec", "v-2": "r-kb"}      # conn-app left out, not walked
        assert len([c for c in walked.await_args_list if c.args[2] == "conn-app"]) == 1      # the failed read, then no walk


async def test_without_a_cache_a_pinned_read_reads_every_source_for_the_pinned_ids() -> None:
    provider = _world(None)

    assert await provider.get_accessible_virtual_record_ids(USER, ORG, virtual_record_ids=PINNED) == EXPECTED
    for call in provider._get_virtual_ids_for_connector.await_args_list:
        assert call.kwargs["virtual_record_ids"] == WANTED
    assert {c.args[2] for c in provider._get_virtual_ids_for_connector.await_args_list} == {"conn-app", "conn-rec"}
    assert provider._get_kb_virtual_ids.await_args.kwargs["virtual_record_ids"] == WANTED
    provider._get_kb_virtual_ids_for_kb.assert_not_called()


async def test_an_unpinned_read_still_uses_the_cache() -> None:
    cache = RecordingCache()
    provider = _provider(cache, apps=[RECORD_LEVEL_CONNECTOR])
    await provider.get_accessible_virtual_record_ids(USER, ORG)
    assert cache.routes == [("cusr", "conn-rec")]


async def test_the_redis_cache_peeks_without_filling() -> None:
    redis = FakeRedis()
    cache = AccessibleRecordsCache(MagicMock(), redis, 300, True)
    assert await cache.peek_app_connector(ORG, "c") is None
    assert await cache.peek_user_connector(ORG, "c", USER) is None
    assert await cache.peek_kb(ORG, "k") is None
    assert not redis.strings and not redis.hashes
    await cache.get_or_compute_app_connector(ORG, "c", AsyncMock(return_value={"v": "r"}))
    assert await cache.peek_app_connector(ORG, "c") == {"v": "r"}


async def test_a_pinned_dated_read_takes_no_shared_timeline_walk() -> None:
    provider = _provider(RecordingCache(), apps=[RECORD_LEVEL_CONNECTOR])
    window = {"source_created_after_ms": 1, "source_created_before_ms": 9}
    await provider.get_accessible_virtual_record_ids(USER, ORG, time_range=window, virtual_record_ids=["v-1"])
    call = provider._get_virtual_ids_for_connector.await_args
    assert call.kwargs["time_range"] == window and call.kwargs["virtual_record_ids"] == ["v-1"]
    assert not call.kwargs.get("with_dates")


async def test_an_empty_pin_reads_nothing_on_every_store() -> None:
    neo4j = _provider(RecordingCache(), apps=[APP_LEVEL_CONNECTOR])
    assert await neo4j.get_accessible_virtual_record_ids(USER, ORG, raise_on_error=True, virtual_record_ids=["", ""]) == {}
    neo4j.get_gated_apps.assert_not_called()
    neo4j.client.execute_query.assert_not_called()

    arango = ArangoHTTPProvider(MagicMock(), MagicMock())
    arango.http_client = MagicMock()
    arango.http_client.execute_aql = AsyncMock()
    arango._get_user_app_ids = AsyncMock()
    assert await arango.get_accessible_virtual_record_ids(USER, ORG, raise_on_error=True, virtual_record_ids=[]) == {}
    arango._get_user_app_ids.assert_not_called()
    arango.http_client.execute_aql.assert_not_called()

    db = MagicMock()
    db.run = AsyncMock()
    pg = PostgresGraphProvider(logging.getLogger("test.pinned"), db)
    assert await pg.get_accessible_virtual_record_ids(USER, ORG, raise_on_error=True, virtual_record_ids=()) == {}
    db.run.assert_not_called()
