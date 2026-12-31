"""The membership token store: one contract, run against the Redis and the pg_state implementations.

A token that was lost, changed or cannot be read never confirms, a bump never creates a key, and a store that refuses writes refuses the
confirm. The ``bump_before_write`` scope sends one bump per virtual record, retries twice, and writes the refused mark once when the
store does not take it."""

# ruff: noqa: ANN401
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest

from app.services import pg_state
from app.services.vector_db import membership_seq as seq
from app.utils.logger import log_record_fields
from tests.support.log_capture import assert_text_free, logged_line
from tests.support.membership_seq import InMemoryMarkGraph, RecordingCounter

#: The real store factory, taken at import (before any fixture runs): the autouse fixture in tests/conftest.py replaces it with an
#: in-memory store, and a test that asks the real one patches this back on its own, leaving every other fixture's patches in place.
REAL_MEMBERSHIP_SEQ = seq.membership_seq

pytestmark = pytest.mark.asyncio


class _Provider:
    key_namespace = "ns:"

    def __init__(self, client: Any) -> None:
        self._client = client

    def get_client(self) -> Any:
        return self._client

    async def resolve(self) -> "_Provider":
        return self


class _PgDouble:
    """The three ``PgState.mtoken_*`` methods over a dict, with the statements' semantics (see pg_state.py)."""

    def __init__(self) -> None:
        self.rows: dict[str, str] = {}
        self.bump_key_orders: list[list[str]] = []
        self.read_only = False

    async def mtoken_open(self, vrid: str, token: str, ttl_seconds: float) -> bool:
        if self.read_only:
            raise RuntimeError("read-only transaction")
        key = pg_state.MEMBERSHIP_TOKEN_PREFIX + vrid
        if key in self.rows:
            return False
        self.rows[key] = "b:" + token
        return True

    async def mtoken_bump(self, vrids: Any, token: str) -> None:
        if self.read_only:
            raise RuntimeError("read-only transaction")
        keys = [pg_state.MEMBERSHIP_TOKEN_PREFIX + v for v in vrids]
        self.bump_key_orders.append(keys)
        for k in keys:
            if k in self.rows:
                self.rows[k] = "s:" + token

    async def mtoken_confirm(self, vrid: str, value: str) -> bool:
        if self.read_only:
            raise RuntimeError("read-only transaction")
        key = pg_state.MEMBERSHIP_TOKEN_PREFIX + vrid
        if self.rows.get(key) == value:
            del self.rows[key]
            return True
        return False


@pytest.fixture(params=["redis", "pg_state"])
def world(request: pytest.FixtureRequest) -> Any:
    if request.param == "redis":
        client = fakeredis.aioredis.FakeRedis(decode_responses=True)
        store = seq.RedisMembershipSeq(_Provider(client).resolve)

        async def lose(vrid: str) -> None:
            await client.delete(f"ns:membership-token:{vrid}")

        return store, lose, client
    pg = _PgDouble()
    store = seq.PgMembershipSeq(pg)

    async def lose_pg(vrid: str) -> None:
        pg.rows.pop(pg_state.MEMBERSHIP_TOKEN_PREFIX + vrid, None)

    return store, lose_pg, pg


async def test_an_unchanged_token_confirms(world: Any) -> None:
    store, _, _ = world
    token = await store.open_token("v1")
    assert token and token.startswith("b:")
    assert await store.confirm_token("v1", token) is True


async def test_a_second_open_of_the_same_record_gets_nothing(world: Any) -> None:
    store, _, _ = world
    assert await store.open_token("v1")
    assert await store.open_token("v1") is None


async def test_a_bump_moves_the_value_so_the_token_no_longer_confirms(world: Any) -> None:
    store, _, _ = world
    token = await store.open_token("v1")
    await store.bump(["v1"])
    assert await store.confirm_token("v1", token) is False


async def test_a_lost_key_never_confirms_and_a_later_bump_does_not_create_it(world: Any) -> None:
    store, lose, _ = world
    token = await store.open_token("v1")
    await lose("v1")
    assert await store.confirm_token("v1", token) is False
    await store.bump(["v1"])
    assert await store.confirm_token("v1", token) is False
    # the key was not recreated by the bump: a new open still wins
    assert await store.open_token("v1") is not None


async def test_a_bump_of_a_record_with_no_key_creates_nothing(world: Any) -> None:
    store, _, backing = world
    await store.bump(["never-opened"])
    assert await store.open_token("never-opened") is not None


async def test_a_token_of_another_record_does_not_confirm(world: Any) -> None:
    store, _, _ = world
    t1 = await store.open_token("v1")
    await store.open_token("v2")
    assert await store.confirm_token("v2", t1) is False


async def test_redis_open_sets_the_long_ttl_and_confirm_shortens_it() -> None:
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = seq.RedisMembershipSeq(_Provider(client).resolve)
    token = await store.open_token("v1")
    key = "ns:membership-token:v1"
    assert await client.ttl(key) > seq.CONFIRMED_KEY_TTL_S
    await store.bump(["v1"])
    assert await client.ttl(key) > seq.CONFIRMED_KEY_TTL_S, "a bump keeps the life the key had"
    token = await store.open_token("v2")
    await store.confirm_token("v2", token)
    assert 0 < await client.ttl("ns:membership-token:v2") <= seq.CONFIRMED_KEY_TTL_S


async def test_redis_that_refuses_writes_fails_the_confirm_so_the_skip_is_refused() -> None:
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = seq.RedisMembershipSeq(_Provider(client).resolve)
    token = await store.open_token("v1")

    async def refuse(*a: Any, **k: Any) -> Any:
        raise ConnectionError("OOM command not allowed when used memory > 'maxmemory'")

    client.eval = refuse
    with pytest.raises(ConnectionError):
        await store.confirm_token("v1", token)


async def test_a_plain_get_would_have_skipped_where_the_script_does_not() -> None:
    """A store that serves reads but refuses writes: the key still reads as the opened token, which a GET-only confirm would take as
    unchanged. The confirm here is a write."""
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = seq.RedisMembershipSeq(_Provider(client).resolve)
    token = await store.open_token("v1")
    assert await client.get("ns:membership-token:v1") == token

    async def refuse(*a: Any, **k: Any) -> Any:
        raise ConnectionError("READONLY")

    client.eval = refuse
    with pytest.raises(ConnectionError):
        await store.confirm_token("v1", token)


async def test_pg_bump_passes_its_keys_sorted() -> None:
    pg = _PgDouble()
    store = seq.PgMembershipSeq(pg)
    await store.bump(["b", "c", "a"])
    assert pg.bump_key_orders[0] == sorted(pg.bump_key_orders[0])


async def test_pg_state_bump_statement_locks_rows_in_key_order_and_does_not_insert() -> None:
    sql = pg_state._MTOKEN_BUMP
    assert "ORDER BY 1 FOR UPDATE" in sql
    assert "INSERT" not in sql.upper()
    assert "clock_timestamp()" in sql and "now()" not in sql


async def test_pg_state_bump_sorts_the_keys_it_sends() -> None:
    sent: list[Any] = []

    class _Tx:
        async def execute(self, sql: str, keys: list[str], token: str) -> None:
            sent.append(keys)

        async def __aenter__(self) -> _Tx:
            return self

        async def __aexit__(self, *a: object) -> None:
            return None

    state = pg_state.PgState(runtime=MagicMock())

    async def _tx(*, write: bool = True) -> _Tx:
        return _Tx()

    state._tx = _tx  # type: ignore[method-assign]
    await state.mtoken_bump(["z", "a", "m", "a"], "t")
    assert sent == [sorted(sent[0])] and len(sent[0]) == 3


# ---- bump_before_write ------------------------------------------------------------------------------------------------------------
@pytest.fixture
def mark_graph() -> InMemoryMarkGraph:
    g = InMemoryMarkGraph()
    seq.set_refused_mark_writer(g)  # type: ignore[arg-type]
    return g


async def test_nested_scopes_send_one_bump_per_record() -> None:
    store = seq.membership_seq()
    async with seq.bump_before_write(["v1", "v2"]):
        async with seq.bump_before_write(["v1"]):
            pass
        async with seq.bump_before_write(["v2", "v3"]):
            pass
    assert store.bumps() == [("v1", "v2"), ("v3",)]  # type: ignore[attr-defined]


async def test_a_scope_ends_with_its_outermost_use() -> None:
    store = seq.membership_seq()
    async with seq.bump_before_write(["v1"]):
        pass
    async with seq.bump_before_write(["v1"]):
        pass
    assert len(store.bumps()) == 2  # type: ignore[attr-defined]


async def test_the_bump_is_sent_before_the_block_runs() -> None:
    store = seq.membership_seq()
    seen: list[int] = []
    async with seq.bump_before_write(["v1"]):
        seen.append(len(store.bumps()))  # type: ignore[attr-defined]
    assert seen == [1]


async def test_a_refused_bump_is_tried_twice_counted_and_writes_one_mark(
    mark_graph: InMemoryMarkGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = seq.membership_seq()
    store.fail_bump = True  # type: ignore[attr-defined]
    failed = RecordingCounter()
    monkeypatch.setattr(seq, "bump_failed", failed)
    async with seq.bump_before_write([f"v{i}" for i in range(500)]):
        pass
    assert len(store.bumps()) == 2, "a refused bump is tried twice"  # type: ignore[attr-defined]
    assert seq.BUMP_TRIES == 2
    assert failed.count() == 1
    assert len(mark_graph.writes) == 1, "a 500-record refused bump is one mark write"
    assert set(mark_graph.writes[0]) == {"id", "mark"} and mark_graph.writes[0]["id"] == seq.REFUSED_MARK_ID


async def test_each_refused_bump_moves_the_mark_to_a_new_value(mark_graph: InMemoryMarkGraph) -> None:
    store = seq.membership_seq()
    store.fail_bump = True  # type: ignore[attr-defined]
    async with seq.bump_before_write(["a"]):
        first = await seq.refused_mark()
    async with seq.bump_before_write(["b"]):
        second = await seq.refused_mark()
    assert first and second and first != second


async def test_a_mark_write_that_fails_after_a_refused_bump_stops_the_operation(mark_graph: InMemoryMarkGraph) -> None:
    store = seq.membership_seq()
    store.fail_bump = True  # type: ignore[attr-defined]
    mark_graph.fail_write = True
    ran = False
    with pytest.raises(seq.MembershipFenceUnavailable):
        async with seq.bump_before_write(["a"]):
            ran = True
    assert not ran


@pytest.mark.parametrize("result", [None, False], ids=["error", "refused"])
async def test_a_mark_write_without_a_positive_acknowledgement_fails_and_stops_the_operation(
    mark_graph: InMemoryMarkGraph, monkeypatch: pytest.MonkeyPatch, result: bool | None
) -> None:
    """The provider contract is True on success, False when refused and None on error: neither of the last two moved the mark."""
    async def upsert(*a: Any, **k: Any) -> bool | None:
        return result

    counted = RecordingCounter()
    monkeypatch.setattr(seq, "refused_mark_writes", counted)
    mark_graph.batch_upsert_nodes = upsert  # type: ignore[method-assign]
    assert await seq.write_refused_mark() is None
    assert counted.count("failed") == 1 and counted.count("written") == 0
    seq.membership_seq().fail_bump = True  # type: ignore[attr-defined]
    ran = False
    with pytest.raises(seq.MembershipFenceUnavailable):
        async with seq.bump_before_write(["a"]):
            ran = True
    assert not ran


async def test_a_mark_write_that_raises_is_logged_once_as_a_classified_failure_without_its_text(
    mark_graph: InMemoryMarkGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def upsert(*a: Any, **k: Any) -> bool:
        raise ConnectionError("driver text that may echo what was sent")

    logged: list[tuple[str, BaseException, dict[str, Any]]] = []
    monkeypatch.setattr(seq.error_class, "log_failure", lambda _lg, event, exc, **kw: logged.append((event, exc, kw)))
    mark_graph.batch_upsert_nodes = upsert  # type: ignore[method-assign]
    assert await seq.write_refused_mark() is None
    assert [(e, type(x), kw) for e, x, kw in logged] == [
        ("membership.refused_mark.write_failed", ConnectionError, {"include_error_text": False})
    ]


async def test_a_refused_bump_with_no_registered_writer_stops_the_operation() -> None:
    store = seq.membership_seq()
    store.fail_bump = True  # type: ignore[attr-defined]
    with pytest.raises(seq.MembershipFenceUnavailable):
        async with seq.bump_before_write(["a"]):
            pass


_HANGS = "hangs"


@pytest.mark.parametrize(
    ("bump", "mark", "expected"),
    [
        (_HANGS, _HANGS, "timeout"),
        (ConnectionError("down"), ConnectionError("down"), "unavailable"),
        (_HANGS, ConnectionError("down"), "unavailable"),
        (_HANGS, False, "internal"),
        (_HANGS, None, "internal"),
        (_HANGS, ValueError("bad document"), "internal"),
        (RuntimeError("read-only"), _HANGS, "internal"),
    ],
    ids=["both time out", "both are down", "one of each", "the mark is refused", "the mark write errs", "the mark write is a bug", "the bump is refused"],
)
async def test_the_fence_error_is_an_outage_only_when_both_failures_were(
    monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph, bump: Any, mark: Any, expected: str
) -> None:
    monkeypatch.setattr(seq, "STORE_CALL_TIMEOUT_S", 0.02)
    monkeypatch.setattr(seq, "MARK_READ_TIMEOUT_S", 0.02)

    async def answer(how: Any) -> Any:
        if how == _HANGS:
            await asyncio.sleep(5)
        if isinstance(how, Exception):
            raise how
        return how

    mark_graph.batch_upsert_nodes = lambda *a, **k: answer(mark)  # type: ignore[method-assign]
    monkeypatch.setattr(seq, "membership_seq", lambda: SimpleNamespace(bump=lambda vrids: answer(bump)))
    with pytest.raises(seq.MembershipFenceUnavailable) as raised:
        async with seq.bump_before_write(["a"]):
            pass
    assert seq.error_class.classify_error(raised.value) == expected


@pytest.mark.parametrize(
    ("tries", "expected"),
    [
        ([RuntimeError("read-only"), TimeoutError()], "internal"),
        ([TimeoutError(), RuntimeError("read-only")], "internal"),
        ([ConnectionError("down"), TimeoutError()], "unavailable"),
    ],
    ids=["refused, then a timeout", "a timeout, then refused", "down, then a timeout"],
)
async def test_the_fence_error_counts_every_try_of_the_bump(
    monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph, tries: list[Exception], expected: str
) -> None:
    bump = AsyncMock(side_effect=tries)
    monkeypatch.setattr(seq, "membership_seq", lambda: SimpleNamespace(bump=bump))
    monkeypatch.setattr(mark_graph, "batch_upsert_nodes", AsyncMock(side_effect=TimeoutError()))
    with pytest.raises(seq.MembershipFenceUnavailable) as raised:
        async with seq.bump_before_write(["a"]):
            pass
    assert bump.await_count == len(tries)
    assert seq.error_class.classify_error(raised.value) == expected


async def test_one_orgs_refused_mark_among_timeouts_keeps_the_fence_error_internal(
    monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph
) -> None:
    answers: list[Any] = [TimeoutError(), False]

    async def upsert(*a: Any, **k: Any) -> bool:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    mark_graph.batch_upsert_nodes = upsert  # type: ignore[method-assign]
    seq.membership_seq().fail_bump = True  # type: ignore[attr-defined]
    with pytest.raises(seq.MembershipFenceUnavailable) as raised:
        async with seq.bump_before_write(["a"], orgs=["org-a", "org-b"]):
            pass
    assert answers == [], "the mark is tried in each org"
    assert seq.error_class.classify_error(raised.value) == "internal"


async def test_a_bump_that_hangs_is_cut_at_half_a_second(monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph) -> None:
    monkeypatch.setattr(seq, "STORE_CALL_TIMEOUT_S", 0.05)

    class _Hang:
        async def bump(self, vrids: Any) -> None:
            await asyncio.sleep(5)

    monkeypatch.setattr(seq, "membership_seq", lambda: _Hang())
    async with seq.bump_before_write(["a"]):
        pass
    assert len(mark_graph.writes) == 1


@pytest.mark.parametrize(
    ("how", "error_class", "error_type"),
    [("refuses", "unavailable", "ConnectionError"), ("hangs", "timeout", "TimeoutError")],
)
async def test_the_unpublished_bump_warning_says_why_the_last_try_failed_without_its_text(
    monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph, caplog: pytest.LogCaptureFixture,
    how: str, error_class: str, error_type: str,
) -> None:
    """A try cut at the timeout and a store that refuses the write are told apart on the line, by class and type only."""
    monkeypatch.setattr(seq, "STORE_CALL_TIMEOUT_S", 0.05)

    class _Store:
        async def bump(self, vrids: Any) -> None:
            if how == "hangs":
                await asyncio.sleep(5)
            raise ConnectionError("store refuses writes")

    monkeypatch.setattr(seq, "membership_seq", lambda: _Store())
    with caplog.at_level(logging.WARNING, logger=seq.logger.name):
        async with seq.bump_before_write(["a"]):
            pass
    line = logged_line(caplog.records, logging.WARNING, "was not published")
    assert line.getMessage() == "A membership token bump for 1 virtual record(s) was not published; the refused mark is written"
    fields = log_record_fields(line)
    assert (fields.get("error_class"), fields.get("error_type")) == (error_class, error_type)
    assert_text_free([line], "store refuses writes")
    assert len(mark_graph.writes) == 1, "the fallback is unchanged: the mark is still written"


async def test_a_refused_bump_with_no_org_bound_writes_the_mark_in_each_org(mark_graph: InMemoryMarkGraph) -> None:
    from app.core import org_context

    orgs_seen: list[str] = []
    real = mark_graph.batch_upsert_nodes

    async def spy(nodes: list[dict], collection: str, transaction: str | None = None) -> bool:
        orgs_seen.append(org_context.current_org_id())
        return await real(nodes, collection, transaction)

    mark_graph.batch_upsert_nodes = spy  # type: ignore[method-assign]
    seq.membership_seq().fail_bump = True  # type: ignore[attr-defined]
    async with seq.bump_before_write(["a"], orgs=["org-a", "org-b"]):
        pass
    assert orgs_seen == ["org-a", "org-b"]


async def test_an_absent_mark_reads_as_none_and_a_read_error_raises(mark_graph: InMemoryMarkGraph) -> None:
    assert await seq.refused_mark() is None
    mark_graph.fail_read = True
    with pytest.raises(ConnectionError):
        await seq.refused_mark()


async def test_first_index_token_is_not_opened_with_the_skip_off(monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph) -> None:
    monkeypatch.delenv(seq.ENV_RESYNC_SKIP, raising=False)
    assert await seq.open_first_index_token("v1") is None
    assert seq.membership_seq().calls == []  # type: ignore[attr-defined]
    assert mark_graph.reads == 0


async def test_first_index_token_seeds_an_absent_mark_then_opens(monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph) -> None:
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
    token, mark = await seq.open_first_index_token("v1")  # type: ignore[misc]
    assert token.startswith("b:") and mark
    assert await seq.refused_mark() == mark


@pytest.mark.parametrize("what", ["seed", "read", "open"])
async def test_first_index_token_fails_closed(monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph, what: str) -> None:
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
    if what == "seed":
        mark_graph.fail_write = True
    elif what == "read":
        mark_graph.fail_read = True
    else:
        seq.membership_seq().fail_open = True  # type: ignore[attr-defined]
    assert await seq.open_first_index_token("v1") is None



async def test_the_redis_provider_is_built_from_the_stored_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.redis import connection_provider_factory as factory

    built: list[Any] = []

    async def prepared(config: Any = None, mode: Any = None) -> str:
        built.append(config)
        return "provider"

    cfg = MagicMock()
    cfg.get_redis_config = AsyncMock(return_value=SimpleNamespace(host="stored-host", port=6380))
    monkeypatch.setattr(factory, "get_prepared_redis_provider", prepared)
    assert await seq._redis_provider(cfg) == "provider"
    assert built[0].host == "stored-host" and built[0].port == 6380


async def test_without_a_registered_configuration_redis_cannot_be_found_and_nothing_falls_back_to_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.redis import connection_provider_factory as factory

    monkeypatch.setattr(seq, "membership_seq", REAL_MEMBERSHIP_SEQ)  # the autouse fake store out of the way: ask the real factory
    monkeypatch.setattr(seq._wiring, "config_service", None)
    monkeypatch.setattr(factory, "uses_pg_state", lambda: False)
    monkeypatch.setattr(factory, "get_redis_provider", lambda *a, **k: pytest.fail("the environment was consulted"))
    with pytest.raises(seq.NoRedisConfigSource):
        seq.membership_seq()


async def test_a_bump_with_no_redis_source_is_a_refused_bump_not_an_exception(monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph) -> None:
    def no_source() -> Any:
        raise seq.NoRedisConfigSource("none")

    monkeypatch.setattr(seq, "membership_seq", no_source)
    async with seq.bump_before_write(["a"]):
        pass
    assert len(mark_graph.writes) == 1


async def test_a_slow_mark_read_means_no_token_and_is_counted(monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph) -> None:
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
    monkeypatch.setattr(seq, "MARK_READ_TIMEOUT_S", 0.05)
    counter = RecordingCounter()
    monkeypatch.setattr(seq, "membership_resync", counter)

    async def slow(*a: Any, **k: Any) -> Any:
        await asyncio.sleep(5)

    mark_graph.get_document = slow  # type: ignore[method-assign]
    assert await seq.open_first_index_token("v1") is None
    assert counter.count("mark_timeout") == 1
    assert seq.membership_seq().calls == []  # type: ignore[attr-defined]



async def test_a_registration_with_a_missing_part_does_not_undo_a_good_one(caplog: pytest.LogCaptureFixture) -> None:
    graph, config = MagicMock(), MagicMock()
    seq.register(graph, config)
    seq.register(None, None)
    assert seq._wiring.graph is graph and seq._wiring.config_service is config
    seq.register(None, MagicMock())
    assert seq._wiring.graph is graph, "a graph of None replaced a registered one"
    assert any("registration already held stays" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(("mode", "refused"), [("inprocess", True), ("standalone", False), ("postgres", False), ("cluster", False)])
async def test_the_skip_is_refused_when_the_tokens_would_live_in_each_processs_own_memory(
    monkeypatch: pytest.MonkeyPatch, mode: str, refused: bool, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
    monkeypatch.setenv("REDIS_MODE", mode)
    monkeypatch.setattr(seq._wiring, "inprocess_logged", False)
    assert seq.resync_skip_enabled() is (not refused)
    assert any("keeps the membership tokens per process" in r.getMessage() for r in caplog.records) is refused


async def test_with_in_process_redis_no_token_is_opened_and_the_store_is_not_called(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
    monkeypatch.setenv("REDIS_MODE", "inprocess")
    assert await seq.open_first_index_token("v1") is None
    assert seq.membership_seq().calls == []  # type: ignore[attr-defined]


@pytest.mark.parametrize(("skip", "blocked"), [("on", True), ("off", True)])
async def test_a_refused_bump_whose_mark_write_also_fails_blocks_the_write_whatever_the_skip_setting(
    monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph, skip: str, blocked: bool
) -> None:
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, skip)
    monkeypatch.setenv("REDIS_MODE", "standalone")
    seq.membership_seq().fail_bump = True  # type: ignore[attr-defined]
    mark_graph.fail_write = True
    ran: list[int] = []
    if blocked:
        with pytest.raises(seq.MembershipFenceUnavailable):
            async with seq.bump_before_write(["v1"]):
                ran.append(1)
        assert ran == []
    else:
        async with seq.bump_before_write(["v1"]):
            ran.append(1)
        assert ran == [1]


async def test_a_refused_bump_whose_mark_landed_does_not_block_the_write(monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph) -> None:
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "on")
    monkeypatch.setenv("REDIS_MODE", "standalone")
    seq.membership_seq().fail_bump = True  # type: ignore[attr-defined]
    async with seq.bump_before_write(["v1"]):
        pass
    assert len(mark_graph.writes) == 1


async def test_a_mark_write_that_hangs_is_cut_and_counts_as_failed(monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph) -> None:
    monkeypatch.setattr(seq, "MARK_READ_TIMEOUT_S", 0.05)

    async def slow(*a: Any, **k: Any) -> bool:
        await asyncio.sleep(5)
        return True

    mark_graph.batch_upsert_nodes = slow  # type: ignore[method-assign]
    assert await asyncio.wait_for(seq.write_refused_mark(), 3) is None


async def test_an_unreadable_redis_configuration_is_a_refused_bump_not_a_bump_to_the_environment_database(
    monkeypatch: pytest.MonkeyPatch, mark_graph: InMemoryMarkGraph
) -> None:
    seen: list[bool] = []

    async def get_redis_config(*, raise_on_error: bool = False) -> SimpleNamespace:
        seen.append(raise_on_error)
        raise ConnectionError("the configuration store is unreachable")

    cfg = SimpleNamespace(get_redis_config=get_redis_config)
    monkeypatch.setattr(seq, "membership_seq", REAL_MEMBERSHIP_SEQ)  # the real factory, so the stored configuration is read
    monkeypatch.setattr(seq._wiring, "config_service", cfg)
    monkeypatch.setattr(seq._wiring, "graph", mark_graph)
    from app.services.redis import connection_provider_factory as factory

    monkeypatch.setattr(factory, "uses_pg_state", lambda: False)
    async with seq.bump_before_write(["v1"]):
        pass
    assert seen and all(seen), "the configuration was read in a way that falls back to the environment"
    assert len(mark_graph.writes) == 1
