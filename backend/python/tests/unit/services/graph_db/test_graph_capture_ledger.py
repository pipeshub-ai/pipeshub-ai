"""What holds the copy's floor in one process: a write being recorded, a write not yet settled, a transaction not yet ended, and for the
write timeout after an abnormal end, a write that may still be running on the server."""
import threading

from app.services.graph_db.capture.ledger import Ledger

T_WRITE = 30.0


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_an_idle_ledger_holds_the_floor_at_the_next_position_it_can_be_given() -> None:
    ledger = Ledger(T_WRITE)
    assert ledger.floor() == 0  # a fresh process has seen no position yet: everything is held
    ledger.saw(12)
    assert ledger.floor() == 12  # a write that starts now is given 12 or more


def test_a_write_being_recorded_holds_the_lowest_position_still_to_be_handed_out() -> None:
    ledger = Ledger(T_WRITE)
    ledger.saw(7)
    ticket = ledger.begin(None)
    assert ledger.floor() == 7
    ledger.recorded(ticket, [9, 8])
    assert (ledger.floor(), ledger.next_seen) == (8, 10)
    ledger.settle(ticket, "done")
    assert ledger.floor() == 10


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
    assert ledger.floor() == 3


def test_an_abnormal_end_holds_the_floor_for_the_write_timeout() -> None:
    clock = Clock()
    ledger = Ledger(T_WRITE, clock)
    ticket = ledger.begin(None)
    ledger.recorded(ticket, [4])
    ledger.settle(ticket, "unknown")
    clock.now += T_WRITE - 1
    assert ledger.floor() == 4
    clock.now += 2
    assert ledger.floor() == 5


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
    assert ledger.floor() == 4


def test_a_held_write_keeps_its_hold_when_its_transaction_commits() -> None:
    clock = Clock()
    ledger = Ledger(T_WRITE, clock)
    ticket = ledger.begin("tx")
    ledger.recorded(ticket, [6])
    ledger.settle(ticket, "unknown")
    ledger.end_transaction("tx", "done")
    assert ledger.floor() == 6
    clock.now += T_WRITE + 1
    assert ledger.floor() == 7



class _Stall:
    """A ticket whose check pauses ``floor()`` in the middle of its rebuild of the ticket set."""

    low, txn, held_until = 0, None, 0.0

    def __init__(self) -> None:
        self.inside, self.go = threading.Event(), threading.Event()

    @property
    def pending(self) -> bool:
        self.inside.set()
        self.go.wait(1.0)
        return True


def test_a_ticket_begun_on_another_thread_during_a_floor_read_is_kept() -> None:
    ledger, stall, begun, floors = Ledger(T_WRITE), _Stall(), [], []
    ledger._tickets.add(stall)
    reader = threading.Thread(target=lambda: floors.append(ledger.floor()))
    reader.start()
    assert stall.inside.wait(5)
    writer = threading.Thread(target=lambda: begun.append(ledger.begin(None)))
    writer.start()
    writer.join(0.2)  # without the lock it is done by now, inside the rebuild
    stall.go.set()
    reader.join(5)
    writer.join(5)
    assert floors == [0]  # unlocked, the rebuild fails ("set changed size during iteration") or drops the new ticket
    assert begun and begun[0] in ledger._tickets  # a lost ticket would stop holding the floor


def test_settled_tickets_leave_the_ledger_without_a_floor_read() -> None:
    ledger = Ledger(30.0, clock=lambda: 1000.0)
    for n in range(1000):
        ticket = ledger.begin(None)
        ledger.recorded(ticket, [n])
        ledger.settle(ticket, "done")
    for n in range(1000, 1010):
        ticket = ledger.begin("t1")
        ledger.recorded(ticket, [n])
        ledger.settle(ticket, "done")
    held = ledger.begin(None)
    ledger.settle(held, "unknown")
    assert len(ledger._tickets) == 11  # the transaction's ten and the one held for the write timeout
    ledger.end_transaction("t1", "done")
    assert ledger._tickets == {held}
