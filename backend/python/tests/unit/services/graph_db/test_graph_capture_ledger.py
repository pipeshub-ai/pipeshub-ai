"""What holds the copy's floor in one process: a write being recorded, a write not yet settled, a transaction not yet ended, and for the
write timeout after an abnormal end, a write that may still be running on the server."""
from app.services.graph_db.capture.ledger import Ledger

T_WRITE = 30.0


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_nothing_recorded_holds_no_floor() -> None:
    assert Ledger(T_WRITE).floor() is None


def test_a_write_being_recorded_holds_the_lowest_position_still_to_be_handed_out() -> None:
    ledger = Ledger(T_WRITE)
    ledger.saw(7)
    ticket = ledger.begin(None)
    assert ledger.floor() == 7
    ledger.recorded(ticket, [9, 8])
    assert (ledger.floor(), ledger.next_seen) == (8, 10)
    ledger.settle(ticket, "done")
    assert ledger.floor() is None


def test_a_settled_write_in_an_open_transaction_holds_until_the_transaction_ends() -> None:
    ledger = Ledger(T_WRITE)
    t1, t2 = ledger.begin("tx1"), ledger.begin("tx2")
    ledger.recorded(t1, [1])
    ledger.recorded(t2, [2])
    ledger.settle(t1, "done")
    ledger.settle(t2, "done")
    assert ledger.floor() == 1
    ledger.end_transaction("tx1", "done")
    assert ledger.floor() == 2
    ledger.end_transaction("tx2", "done")
    assert ledger.floor() is None


def test_an_abnormal_end_holds_the_floor_for_the_write_timeout() -> None:
    clock = Clock()
    ledger = Ledger(T_WRITE, clock)
    ticket = ledger.begin(None)
    ledger.recorded(ticket, [4])
    ledger.settle(ticket, "unknown")
    clock.now += T_WRITE - 1
    assert ledger.floor() == 4
    clock.now += 2
    assert ledger.floor() is None


def test_a_transaction_that_ended_abnormally_holds_its_writes_for_the_write_timeout() -> None:
    clock = Clock()
    ledger = Ledger(T_WRITE, clock)
    ticket = ledger.begin("tx")
    ledger.recorded(ticket, [3])
    ledger.settle(ticket, "done")
    ledger.end_transaction("tx", "unknown")
    clock.now += T_WRITE - 1
    assert ledger.floor() == 3
    clock.now += 2
    assert ledger.floor() is None


def test_a_held_write_keeps_its_hold_when_its_transaction_commits() -> None:
    clock = Clock()
    ledger = Ledger(T_WRITE, clock)
    ticket = ledger.begin("tx")
    ledger.recorded(ticket, [6])
    ledger.settle(ticket, "unknown")
    ledger.end_transaction("tx", "done")
    assert ledger.floor() == 6
    clock.now += T_WRITE + 1
    assert ledger.floor() is None
