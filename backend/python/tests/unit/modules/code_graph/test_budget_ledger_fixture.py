"""The directory's ledger fixture removes the reservations a test added and nothing else.

Restoring a whole snapshot would put back a reservation that was released while the test ran (a budget's finalizer, or the test itself) and
leave it held for every later test.
"""
from __future__ import annotations

from app.modules.code_graph import build_budget
from app.modules.code_graph.build_budget import BuildBudget

from .conftest import drop_reservations_added_since, ledger_owners


class _Plenty:
    def available(self) -> int:
        return 1 << 40


def _admitted() -> BuildBudget:
    budget = BuildBudget(source=_Plenty())
    budget.admit(1 << 30)
    return budget


def test_a_reservation_released_during_the_test_stays_released() -> None:
    held = _admitted()                        # there when the test starts
    before = ledger_owners()
    assert id(held) in before
    held.release()                            # released while the test runs
    drop_reservations_added_since(before)
    assert id(held) not in ledger_owners()


def test_a_reservation_the_test_added_and_kept_is_removed() -> None:
    before = ledger_owners()
    kept = _admitted()
    assert id(kept) in ledger_owners()
    drop_reservations_added_since(before)
    assert id(kept) not in ledger_owners()


def test_a_reservation_that_was_there_and_is_still_held_is_left_alone() -> None:
    held = _admitted()
    before = ledger_owners()
    drop_reservations_added_since(before)
    assert id(held) in build_budget._LEDGER
    held.release()
