"""The membership token on ``pg_state`` against a real PostgreSQL: the one-statement open, bump and confirm, the sorted lock order of a
bump, and the row policies that decide which service roles may write ``state:mtoken:`` keys.

Two ``PgState`` objects stand for two processes (each its own pool). The bump never creates a key; a role whose policy refuses the key
updates 0 rows without an error, which a bump cannot tell from an absent key, so the roles that run a bump point are checked here."""

import asyncio

import asyncpg
import pytest

from app.services import pg_state
from app.services.pg_runtime import RuntimeDb
from app.services.pg_state import PgState
from app.services.vector_db.membership_seq import OPENED_TOKEN_PREFIX, PgMembershipSeq


@pytest.fixture
def two(runtime) -> tuple[PgState, PgState]:
    return PgState(runtime), PgState(RuntimeDb())


async def _value(state: PgState, vrid: str) -> str | None:
    async with await state._tx(write=False) as tx:
        return await tx.fetchval(pg_state._GET, pg_state.MEMBERSHIP_TOKEN_PREFIX + vrid)


async def test_open_bump_confirm_round_trip(two, uid) -> None:
    a, _ = two
    store = PgMembershipSeq(a)
    token = await store.open_token(f"v-{uid}")
    assert token and token.startswith(OPENED_TOKEN_PREFIX)
    assert await store.open_token(f"v-{uid}") is None
    assert await store.confirm_token(f"v-{uid}", token) is True
    assert await _value(a, f"v-{uid}") is None, "a confirm spends the key"


async def test_a_bump_from_another_process_stops_the_confirm(two, uid) -> None:
    a, b = two
    token = await PgMembershipSeq(a).open_token(f"v-{uid}")
    await PgMembershipSeq(b).bump([f"v-{uid}"])
    assert (await _value(a, f"v-{uid}")).startswith("s:")
    assert await PgMembershipSeq(a).confirm_token(f"v-{uid}", token) is False


async def test_a_bump_creates_no_key(two, uid) -> None:
    a, _ = two
    await PgMembershipSeq(a).bump([f"never-{uid}"])
    assert await _value(a, f"never-{uid}") is None


async def test_an_expired_key_neither_confirms_nor_bumps(two, uid) -> None:
    a, _ = two
    vrid = f"v-{uid}"
    assert await a.mtoken_open(vrid, "t", 1) is True
    await asyncio.sleep(1.3)
    assert await a.mtoken_confirm(vrid, "b:t") is False
    await a.mtoken_bump([vrid], "x")
    assert await _value(a, vrid) is None


async def test_a_read_only_session_fails_the_confirm(runtime, uid, monkeypatch) -> None:
    state = PgState(runtime)
    vrid = f"v-{uid}"
    await state.mtoken_open(vrid, "t", 60)

    async def read_only(*, write: bool = True):  # noqa: ANN202
        return (await runtime.db()).runtime_uow(write=False)

    monkeypatch.setattr(state, "_tx", read_only)
    # The unit of work passes SQLSTATE 25006 through unchanged (it is not a typed DbError); the skip treats any confirm error as a refusal.
    with pytest.raises(asyncpg.exceptions.ReadOnlySQLTransactionError):
        await state.mtoken_confirm(vrid, "b:t")


async def _contend(state_a: PgState, state_b: PgState, keys: list[str], bump) -> int:
    deadlocks = 0
    for _ in range(60):
        results = await asyncio.gather(bump(state_a, keys), bump(state_b, list(reversed(keys))), return_exceptions=True)
        deadlocks += sum(1 for r in results if isinstance(r, Exception) and "deadlock" in str(r).lower())
    return deadlocks


async def test_overlapping_bumps_in_opposite_orders_never_deadlock(two, uid) -> None:
    a, b = two
    vrids = [f"v{i}-{uid}" for i in range(12)]
    for v in vrids:
        await a.mtoken_open(v, "t", 60)

    async def sorted_bump(state: PgState, keys: list[str]) -> None:
        await state.mtoken_bump(keys, "x")

    assert await _contend(a, b, vrids, sorted_bump) == 0


async def test_a_bump_that_locks_one_key_at_a_time_in_arrival_order_deadlocks_under_the_same_schedule(two, uid) -> None:
    """Negative control: a bump written as one update per key in one transaction, keys in arrival order, deadlocks under the schedule above.
    The shipped statement locks the rows it names in key order, whatever order they were passed in."""
    a, b = two
    vrids = [f"v{i}-{uid}" for i in range(12)]
    for v in vrids:
        await a.mtoken_open(v, "t", 60)

    async def per_key_bump(state: PgState, keys: list[str]) -> None:
        async with await state._tx() as tx:
            for k in keys:
                await tx.execute(
                    "UPDATE platform.kv_entries SET value = convert_to('s:x', 'UTF8') WHERE key = $1",
                    pg_state.MEMBERSHIP_TOKEN_PREFIX + k,
                )
                await asyncio.sleep(0.01)

    assert await _contend(a, b, vrids, per_key_bump) > 0


async def test_the_connectors_role_updates_exactly_one_row(two, uid) -> None:
    a, _ = two
    vrid = f"v-{uid}"
    await a.mtoken_open(vrid, "t", 60)
    async with await a._tx() as tx:
        status = await tx.execute(pg_state._MTOKEN_BUMP, [pg_state.MEMBERSHIP_TOKEN_PREFIX + vrid], "x")
    assert status.endswith(" 1")


async def test_the_indexing_role_updates_exactly_one_row(indexing_runtime, uid) -> None:
    state = PgState(indexing_runtime)
    vrid = f"v-{uid}"
    assert await state.mtoken_open(vrid, "t", 60) is True
    async with await state._tx() as tx:
        status = await tx.execute(pg_state._MTOKEN_BUMP, [pg_state.MEMBERSHIP_TOKEN_PREFIX + vrid], "x")
    assert status.endswith(" 1")
    assert await state.mtoken_confirm(vrid, "s:x") is True


async def test_the_query_role_updates_exactly_one_row(query_runtime, uid) -> None:
    state = PgState(query_runtime)
    vrid = f"v-{uid}"
    assert await state.mtoken_open(vrid, "t", 60) is True
    async with await state._tx() as tx:
        status = await tx.execute(pg_state._MTOKEN_BUMP, [pg_state.MEMBERSHIP_TOKEN_PREFIX + vrid], "x")
    assert status.endswith(" 1")
    assert await state.mtoken_confirm(vrid, "s:x") is True
