"""A connector's classes kept per kg epoch (``kg.read.connector_classes``): judged from the index they give the same sets as ``class_verdicts`` over every class, they are kept
under the epoch every statement of their read saw and only then, a newer epoch reads them again, and the cache is bounded by clauses with the least recently used going first."""
from __future__ import annotations

import contextvars
import json
import random
import threading

import pytest

from app.services.graph_db.postgres.kg import read as kg_read

SELF = kg_read.SELF


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kg_read, "LITERALS_KEPT", kg_read._Literals())
    monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())


def _ix(classes: dict, answers: dict) -> kg_read.ClassIndex:
    return kg_read.index_classes(classes.items(), {sk: a for sk, a in answers.items() if a is not None})


async def _verdicts(monkeypatch: pytest.MonkeyPatch, classes: dict, answers: dict, granted: set, by_sk: bool) -> tuple[set, set, set]:
    """``class_verdicts`` (the evaluation of every clause) as ``class_sets`` turns it into sets, with LITERALS answering ``answers``."""
    async def literals(tx: object, org: str, lits: list, **_: object) -> dict:
        return {sk: answers.get(sk) for sk in lits}
    monkeypatch.setattr(kg_read, "literals", literals)
    v = await kg_read.class_verdicts(None, "o1", classes, granted, by_sk=by_sk, sorts_off_held=True)
    return {c for c, x in v.items() if x and x[0]}, {c for c, x in v.items() if x and x[1] and not x[0]}, {c for c, x in v.items() if x is None}


def _judged(classes: dict, answers: dict, granted: set, by_sk: bool) -> tuple[set, set, set]:
    ix = _ix(classes, answers)
    plain, own = kg_read.judge(ix, granted, by_sk=by_sk)
    return plain, own, set(ix.unvouched)


# literal sks 1-9: 1-6 live (ids n1..n6), 7 deleted (n7), 8 not vouched for (a leaf, alien or held twice), 9 live and also named by id n1 (one id, two keys)
ANSWERS = {1: ("n1", False), 2: ("n2", False), 3: ("n3", False), 4: ("n4", False), 5: ("n5", False), 6: ("n6", False), 7: ("n7", True), 8: None, 9: ("n1", False)}
CLASSES = {
    10: [[1]], 11: [[1, 2]], 12: [[SELF]], 13: [[SELF, 3]], 14: [[]], 15: [[4], [SELF, 5]], 16: [[2, 8]], 17: [[7]], 18: [[SELF, 7], [6]], 19: [[9]],
    20: [[3, 4, 5], [SELF]], 21: [[SELF, 1, 2], [1, 2]], 22: [[1], [8]], 23: [], 24: [[5, 5], [SELF, SELF]],
}
VIEWERS = {
    "no grants": set(), "one direct grant": {"n1"}, "group grants": {"n2", "n3", "n4", "n5"}, "a deleted node granted": {"n7", "n6"},
    "everything": {f"n{i}" for i in range(1, 10)}, "an alien id": {"elsewhere"},
}


@pytest.mark.parametrize("viewer", sorted(VIEWERS))
@pytest.mark.parametrize("by_sk", [False, True], ids=["by_id", "by_sk"])
async def test_the_index_judges_every_viewer_as_the_evaluation_of_every_clause(monkeypatch, viewer, by_sk) -> None:
    """Empty grants, a direct grant, a group's grants, a deleted node's, all of them and an id kg does not hold, by id and by kg key: the same plain, own and unvouched sets."""
    granted = VIEWERS[viewer]
    if by_sk:
        granted = {sk for sk, a in ANSWERS.items() if a is not None and a[0] in granted} | ({8} if viewer == "everything" else set())
    assert _judged(CLASSES, ANSWERS, granted, by_sk) == await _verdicts(monkeypatch, CLASSES, ANSWERS, granted, by_sk)


@pytest.mark.parametrize("viewer", sorted(VIEWERS))
@pytest.mark.parametrize("by_sk", [False, True], ids=["by_id", "by_sk"])
def test_two_merged_indexes_judge_every_viewer_as_one_index_of_both(viewer, by_sk) -> None:
    """``merge_index`` (a root's kept index grown by the classes a later browse reads): split the classes in two, each indexed against the answers of its own literals, and the
    merged index gives the sets one index of every class gives, and holds every class id once."""
    granted = VIEWERS[viewer]
    if by_sk:
        granted = {sk for sk, a in ANSWERS.items() if a is not None and a[0] in granted}
    whole = _ix(CLASSES, ANSWERS)
    ids = sorted(CLASSES)
    halves = [{c: CLASSES[c] for c in ids[::2]}, {c: CLASSES[c] for c in ids[1::2]}]
    parts = [_ix(h, {sk: a for sk, a in ANSWERS.items() if any(sk in clause for cl in h.values() for clause in cl)}) for h in halves]
    merged = kg_read.merge_index(*parts)
    assert merged.ids == whole.ids and merged.n == whole.n == len(CLASSES) and merged.unvouched == whole.unvouched and merged.clauses == whole.clauses
    assert kg_read.judge(merged, granted, by_sk=by_sk) == kg_read.judge(whole, granted, by_sk=by_sk)


async def test_a_revoked_grant_is_judged_from_the_same_index(monkeypatch) -> None:
    """The index holds nothing of a viewer: the same index judges the grants before and after one is revoked, each as the full evaluation does."""
    ix = _ix(CLASSES, ANSWERS)
    before, after = {"n1", "n2", "n3"}, {"n1", "n3"}
    for granted in (before, after):
        plain, own = kg_read.judge(ix, granted)
        assert (plain, own, set(ix.unvouched)) == await _verdicts(monkeypatch, CLASSES, ANSWERS, granted, False)
    assert 11 in kg_read.judge(ix, before)[0] and 11 not in kg_read.judge(ix, after)[0]


async def test_random_classes_and_viewers_are_judged_as_the_evaluation_of_every_clause(monkeypatch) -> None:
    rnd = random.Random(7)
    for _ in range(300):
        sks = list(range(1, rnd.randint(2, 30)))
        answers = {sk: rnd.choice([None, (f"n{rnd.randint(1, 20)}", False), (f"n{rnd.randint(1, 20)}", True), (f"n{sk}", False)]) for sk in sks}
        classes = {c: [[*rnd.sample(sks, rnd.randint(0, min(4, len(sks)))), *([SELF] if rnd.random() < 0.3 else [])] for _ in range(rnd.randint(0, 4))]
                   for c in range(rnd.randint(0, 40))}
        by_sk = rnd.random() < 0.5
        granted = set(rnd.sample(sks, rnd.randint(0, len(sks)))) if by_sk else {f"n{rnd.randint(1, 20)}" for _ in range(rnd.randint(0, 10))}
        assert _judged(classes, answers, granted, by_sk) == await _verdicts(monkeypatch, classes, answers, granted, by_sk)


def test_kept_per_connector_and_epoch_and_never_replaced_by_an_older_epoch() -> None:
    kept = kg_read._classes_kept()
    a, b = _ix({1: [[1]]}, ANSWERS), _ix({2: [[2]]}, ANSWERS)
    assert kept.keep(("o1", 5), 3, a)
    assert kept.at(("o1", 5), 3) is a and kept.at(("o1", 6), 3) is None and kept.at(("o2", 5), 3) is None
    assert kept.at(("o1", 5), 2) is None and kept.at(("o1", 5), 3) is a          # asked at an older epoch (a unit begun before the write): not served, still kept
    kept.keep(("o1", 5), 2, b)                                                  # read at an older epoch than kept: not kept
    assert kept.at(("o1", 5), 3) is a
    assert kept.at(("o1", 5), 4) is None and kept.at(("o1", 5), 3) is None       # a newer epoch: the entry goes
    assert kept.used == 0


def test_the_cap_evicts_the_least_recently_used_and_refuses_what_never_fits(monkeypatch) -> None:
    monkeypatch.setattr(kg_read, "CLASS_CACHE_MAX", 3)
    kept = kg_read._classes_kept()
    one, two = _ix({1: [[1]]}, ANSWERS), _ix({1: [[1]], 2: [[2]]}, ANSWERS)
    kept.keep(("o1", 1), 1, one)
    kept.keep(("o1", 2), 1, one)
    assert kept.at(("o1", 1), 1) is one                                         # 1 is now used more recently than 2
    kept.keep(("o1", 3), 1, two)
    assert kept.at(("o1", 2), 1) is None and kept.at(("o1", 1), 1) is one and kept.at(("o1", 3), 1) is two and kept.used == 3
    assert kept.keep(("o1", 4), 1, _ix({c: [[1]] for c in range(4)}, ANSWERS)) is False and kept.at(("o1", 4), 1) is None and kept.used == 3
    monkeypatch.setattr(kg_read, "CLASS_CACHE_MAX", 0)                         # 0: nothing kept
    assert kg_read._classes_kept().keep(("o1", 1), 1, one) is False


class _Tx:
    """A unit at ``epoch``: the connector's classes are ``classes``; LITERALS answers ANSWERS. ``classes_epoch`` / ``literals_epoch``: the epoch those statements saw (a write
    committed in between, read committed). Counts the class reads."""

    def __init__(self, classes: dict, epoch: int = 1, *, classes_epoch: int | None = None, literals_epoch: int | None = None) -> None:
        self.doc = "\n".join(f"{c} {json.dumps(cl)}" for c, cl in classes.items())      # as CLASSES_AT renders them
        self.n = len(classes)
        self.epoch, self.classes_epoch, self.literals_epoch = epoch, classes_epoch or epoch, literals_epoch or epoch
        self.reads = 0

    async def fetchval(self, sql: str, *args: object) -> object:
        if sql == kg_read.EPOCH:
            return self.epoch
        assert sql in (kg_read.SORTS_OFF, kg_read.SORTS_BACK)
        return "on"

    async def fetchrow(self, sql: str, org: str, *args: object) -> dict:
        if sql == kg_read.CLASSES_AT:
            self.reads += 1
            return {"n": self.n, "doc": self.doc if self.n < args[1] else "", "epoch": self.classes_epoch}
        assert sql == kg_read.LITERALS
        got = {sk: ANSWERS.get(sk) for sk in args[0]}
        held = {sk: a for sk, a in got.items() if a is not None}
        return {"sks": list(held), "ids": [a[0] for a in held.values()], "deleted": [a[1] for a in held.values()], "epoch": self.literals_epoch}


async def test_a_connector_is_read_once_per_epoch_and_again_after_a_write() -> None:
    tx = _Tx(CLASSES)
    first = await kg_read.connector_classes(tx, "o1", 7, 100)
    assert await kg_read.connector_classes(tx, "o1", 7, 100) is first and tx.reads == 1
    assert await kg_read.connector_classes(_Tx(CLASSES), "o1", 8, 100) is not first      # another connector: its own entry
    tx.epoch = tx.classes_epoch = tx.literals_epoch = 2
    again = await kg_read.connector_classes(tx, "o1", 7, 100)
    assert again is not first and tx.reads == 2 and kg_read.CLASSES_KEPT.at(("o1", 7), 2) is again


@pytest.mark.parametrize("seen", ["classes", "literals"])
async def test_a_read_that_saw_a_later_write_is_used_but_never_kept(seen) -> None:
    """Read committed: the classes, or a chunk of the literals, saw a write the unit's epoch did not. The index answers this unit and is not kept under that epoch."""
    tx = _Tx(CLASSES, epoch=1, **{f"{seen}_epoch": 2})
    ix = await kg_read.connector_classes(tx, "o1", 7, 100)
    assert ix is not None and ix.n == len(CLASSES)
    assert kg_read.CLASSES_KEPT.at(("o1", 7), 1) is None and kg_read.CLASSES_KEPT.at(("o1", 7), 2) is None


async def test_a_connector_over_the_bound_is_counted_once_per_epoch_and_a_kept_one_is_bounded_per_caller() -> None:
    tx = _Tx(CLASSES)
    assert await kg_read.connector_classes(tx, "o1", 7, 3) is None
    assert await kg_read.connector_classes(tx, "o1", 7, 3) is None and tx.reads == 1      # the count over the bound is kept for the epoch
    assert await kg_read.connector_classes(tx, "o1", 7, 2) is None and tx.reads == 1      # and answers a lower bound too
    assert await kg_read.connector_classes(tx, "o1", 7, 100) is not None and tx.reads == 2      # a higher bound: the kept count says nothing of it
    assert await kg_read.connector_classes(tx, "o1", 7, 3) is None and tx.reads == 2      # kept, but a caller with a lower bound decides none by class
    tx.epoch = tx.classes_epoch = tx.literals_epoch = 2
    assert await kg_read.connector_classes(tx, "o1", 7, 3) is None and tx.reads == 3      # a write: counted again


async def test_a_count_over_the_bound_that_saw_a_later_write_is_never_kept() -> None:
    tx = _Tx(CLASSES, epoch=1, classes_epoch=2)
    assert await kg_read.connector_classes(tx, "o1", 7, 3) is None
    assert kg_read.CLASSES_KEPT.by_key == {}
    assert await kg_read.connector_classes(tx, "o1", 7, 3) is None and tx.reads == 2


async def test_a_large_class_document_is_parsed_off_the_event_loop_with_the_callers_context(monkeypatch) -> None:
    monkeypatch.setattr(kg_read, "PARSE_INLINE_MAX", 0)
    mark: contextvars.ContextVar[str] = contextvars.ContextVar("mark")
    mark.set("caller")
    ran: list[tuple[str, bool, str]] = []
    for name in ("_literals_of", "_index"):
        def spy(*a: object, real=getattr(kg_read, name), name=name) -> object:
            ran.append((name, threading.current_thread() is threading.main_thread(), mark.get("none")))
            return real(*a)
        monkeypatch.setattr(kg_read, name, spy)
    assert await kg_read.connector_classes(_Tx(CLASSES), "o1", 7, 100) is not None
    assert ran == [("_literals_of", False, "caller"), ("_index", False, "caller")]


def test_the_literals_of_a_class_line_are_every_number_but_the_class_id() -> None:
    doc = "\n".join(f"{c} {json.dumps(cl)}" for c, cl in CLASSES.items())
    assert kg_read._literals_of(doc) == sorted({x for cl in CLASSES.values() for clause in cl for x in clause if x != SELF})
    assert list(kg_read._lines(doc)) == list(CLASSES.items())


def test_empty_connectors_count_against_the_cap_and_a_cap_of_zero_keeps_none(monkeypatch) -> None:
    """A source with no class has no clause, but its entry still takes a place: distinct empty sources cannot pile up past the cap, and a cap of 0 keeps nothing."""
    empty = _ix({}, ANSWERS)
    assert empty.clauses == 0
    monkeypatch.setattr(kg_read, "CLASS_CACHE_MAX", 2)
    kept = kg_read._classes_kept()
    for app in range(5):
        assert kept.keep(("o1", app), 1, empty)
    assert list(kept.by_key) == [("o1", 3), ("o1", 4)] and kept.used == 2
    monkeypatch.setattr(kg_read, "CLASS_CACHE_MAX", 0)
    assert kg_read._classes_kept().keep(("o1", 9), 1, empty) is False
