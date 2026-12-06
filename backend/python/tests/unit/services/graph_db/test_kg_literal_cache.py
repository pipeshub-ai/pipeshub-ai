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

    def __init__(self, reads: list[list[int]], epoch: int = 1, delay: float = 0.02, fail: bool = False) -> None:
        self.reads, self.epoch, self.delay, self.fail = reads, epoch, delay, fail

    async def fetchval(self, sql: str, *args: object) -> int:
        assert sql == kg_read.EPOCH
        return self.epoch

    async def fetchrow(self, sql: str, org: str, sks: list[int]) -> dict:
        assert sql == kg_read.LITERALS
        await asyncio.sleep(self.delay)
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
