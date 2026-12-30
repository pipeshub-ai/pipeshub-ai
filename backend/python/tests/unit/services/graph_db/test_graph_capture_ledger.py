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
        if not self.go.wait(5):
            raise AssertionError("the test never let the floor read go on")  # the reader appends no floor, so the test fails
        return True


class _AskedLock:
    """The ledger's lock, which tells when the writer thread asks for it."""

    def __init__(self) -> None:
        self._lock, self.asked = threading.Lock(), threading.Event()

    def __enter__(self) -> None:
        if threading.current_thread().name == "writer":
            self.asked.set()
        self._lock.acquire()

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


def test_a_ticket_begun_on_another_thread_during_a_floor_read_is_kept() -> None:
    ledger, stall, lock, begun, floors = Ledger(T_WRITE), _Stall(), _AskedLock(), [], []
    ledger._lock = lock  # type: ignore[assignment]
    ledger._tickets.add(stall)
    reader = threading.Thread(target=lambda: floors.append(ledger.floor()))
    reader.start()
    assert stall.inside.wait(5)
    writer = threading.Thread(target=lambda: begun.append(ledger.begin(None)), name="writer")
    writer.start()
    # the writer is either waiting for the lock or, if begin took none, done inside the rebuild: only then may the reader go on
    for _ in range(500):
        if lock.asked.is_set() or not writer.is_alive():
            break
        writer.join(0.01)
    else:
        raise AssertionError("the writer neither asked for the lock nor finished")
    stall.go.set()
    reader.join(5)
    writer.join(5)
    assert not reader.is_alive() and not writer.is_alive()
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
