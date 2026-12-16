"""The literals kept per org and epoch (``kg.read._Literals``): answers of one epoch only, never of an older one than kept, and never past the cap."""
from __future__ import annotations

import asyncio

from app.services.graph_db.postgres.kg import read as kg_read


def test_answers_are_kept_for_their_epoch_and_replaced_only_by_a_newer_one(monkeypatch) -> None:
    kept = kg_read._Literals()
    kept.keep("o1", 5, {1: ("a", False), 2: None})
    assert kept.at("o1", 5) == {1: ("a", False), 2: None} and kept.at("o1", 6) == {} and kept.at("o2", 5) == {}
    kept.keep("o1", 4, {3: ("c", False)})                # read in a unit begun before the last write: not kept
    assert kept.at("o1", 4) == {} and 3 not in kept.at("o1", 5)
    kept.keep("o1", 5, {3: ("c", True)})                 # more of the same epoch: added
    assert kept.at("o1", 5)[3] == ("c", True)
    kept.keep("o1", 7, {1: None})                        # a newer epoch: the org's answers are that epoch's only
    assert kept.at("o1", 7) == {1: None} and kept.at("o1", 5) == {}
    kept.keep("o2", 1, {9: ("z", False)})
    assert kept.size() == 2


def test_nothing_is_kept_past_the_cap(monkeypatch) -> None:
    monkeypatch.setattr(kg_read, "LITERAL_CACHE_MAX", 3)
    kept = kg_read._Literals()
    kept.keep("o1", 1, {1: None, 2: None})
    assert kept.keep("o2", 1, {3: None, 4: None}) is False      # past the cap: not kept (the read still answers), and said so for the metric
    assert kept.at("o2", 1) == {} and kept.size() == 2
    assert kept.keep("o1", 2, {5: None, 6: None, 7: None}) is True     # o1's older answers go with the new epoch, so these fit
    assert kept.at("o1", 2) == {5: None, 6: None, 7: None} and kept.size() == 3


class _Tx:
    """A unit at ``epoch``: LITERALS answers every asked sk as id ``n<sk>`` after ``delay`` seconds (or fails), and counts the sks it read."""

    def __init__(self, reads: list[list[int]], epoch: int = 1, delay: float = 0.02, fail: bool = False, gate: asyncio.Event | None = None) -> None:
        self.reads, self.epoch, self.delay, self.fail, self.gate = reads, epoch, delay, fail, gate

    async def fetchval(self, sql: str, *args: object) -> int:
        assert sql == kg_read.EPOCH
        return self.epoch

    async def fetchrow(self, sql: str, org: str, sks: list[int]) -> dict:
        assert sql == kg_read.LITERALS
        await asyncio.sleep(self.delay)
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError("statement failed")
        self.reads.append(list(sks))
        return {"sks": sks, "ids": [f"n{sk}" for sk in sks], "deleted": [False] * len(sks), "epoch": self.epoch}


async def test_concurrent_units_of_one_epoch_read_a_literal_once(monkeypatch) -> None:
    """16 listings that start together, with nothing kept, read the connector's literals once in the process: the others wait for that read and take what it kept.
    A unit that also needs literals the read did not ask for reads only those, and a unit of another epoch reads its own."""
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    reads: list[list[int]] = []
    lits = list(range(1, 101))
    got = await asyncio.gather(*(kg_read.literals(_Tx(reads), "o1", lits) for _ in range(16)))
    assert reads == [lits] and all(g == {sk: (f"n{sk}", False) for sk in lits} for g in got)
    reads.clear()
    more = await asyncio.gather(kg_read.literals(_Tx(reads), "o1", [1, 200]), kg_read.literals(_Tx(reads, epoch=2), "o1", [1]))
    assert sorted(reads) == [[1], [200]] and more[0] == {1: ("n1", False), 200: ("n200", False)} and more[1] == {1: ("n1", False)}
    assert not kg_read._READING


async def test_a_failed_read_leaves_its_waiters_one_read_of_their_own(monkeypatch) -> None:
    """The read three units waited for fails: they read the literals again once, not once each (the first to wake reads, the others wait for it)."""
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    reads: list[list[int]] = []
    failed, *got = await asyncio.gather(kg_read.literals(_Tx(reads, fail=True), "o1", [1, 2]), *(kg_read.literals(_Tx(reads), "o1", [1, 2]) for _ in range(3)),
                                        return_exceptions=True)
    assert isinstance(failed, RuntimeError) and got == [{1: ("n1", False), 2: ("n2", False)}] * 3 and reads == [[1, 2]] and not kg_read._READING


async def test_a_waiter_finds_the_read_another_waiter_started_after_the_first_ended(monkeypatch) -> None:
    """A asks for [1], B and C for [1, 2], all at once: after A's read, B reads 2 and C waits for B's read instead of reading 2 as well."""
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    reads: list[list[int]] = []
    a, b, c = await asyncio.gather(*(kg_read.literals(_Tx(reads), "o1", lits) for lits in ([1], [1, 2], [1, 2])))
    assert reads == [[1], [2]] and a == {1: ("n1", False)} and b == c == {1: ("n1", False), 2: ("n2", False)} and not kg_read._READING


async def test_a_waiter_reads_itself_once_its_wait_is_spent(monkeypatch) -> None:
    """The wait for another unit's read is bounded (its transaction is idle meanwhile): past SHARED_WAIT_S the waiter reads its literals itself."""
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    monkeypatch.setattr(kg_read, "SHARED_WAIT_S", 0.05)
    reads: list[list[int]] = []
    held = asyncio.Event()                              # the other unit's read does not end until the waiter has given up and read
    slow = asyncio.create_task(kg_read.literals(_Tx(reads, delay=0, gate=held), "o1", [1]))
    await asyncio.sleep(0)
    assert await kg_read.literals(_Tx(reads, delay=0), "o1", [1]) == {1: ("n1", False)}
    assert reads == [[1]] and not slow.done()
    held.set()
    await slow


async def test_a_spent_wait_takes_the_chunks_the_other_read_kept_so_far(monkeypatch) -> None:
    """The other unit reads in chunks and keeps each as it goes: a waiter whose wait is spent reads only the chunks not kept yet."""
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    monkeypatch.setattr(kg_read, "SHARED_WAIT_S", 0.05)
    monkeypatch.setattr(kg_read, "CHUNK", 2)
    reads: list[list[int]] = []
    first, second = asyncio.Event(), asyncio.Event()

    class _Chunked(_Tx):                                # the other unit's first chunk ends at ``first``, its second at ``second``
        async def fetchrow(self, sql: str, org: str, sks: list[int]) -> dict:
            await (first if sks == [1, 2] else second).wait()
            return await super().fetchrow(sql, org, sks)
    other = asyncio.create_task(kg_read.literals(_Chunked(reads, delay=0), "o1", [1, 2, 3, 4]))
    await asyncio.sleep(0)                              # the other read has started and waits on its first chunk
    assert kg_read._READING
    waiter = asyncio.create_task(kg_read.literals(_Tx(reads, delay=0), "o1", [1, 2, 3, 4]))
    await asyncio.sleep(0)                              # the waiter waits for the other read, with nothing kept yet
    first.set()
    assert await waiter == {sk: (f"n{sk}", False) for sk in (1, 2, 3, 4)}
    assert reads == [[1, 2], [3, 4]] and not other.done()
    second.set()
    await other


async def test_with_the_cache_full_waiters_take_the_reads_own_answers(monkeypatch) -> None:
    """The cache keeps nothing more (its cap is reached): the units that waited for a read still take its answers instead of reading the literals again one after another."""
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    monkeypatch.setattr(kg_read, "LITERAL_CACHE_MAX", 0)
    reads: list[list[int]] = []
    got = await asyncio.gather(*(kg_read.literals(_Tx(reads), "o1", [1, 2]) for _ in range(4)))
    assert reads == [[1, 2]] and got == [{1: ("n1", False), 2: ("n2", False)}] * 4 and kg_read.LITERALS_KEPT.size() == 0
