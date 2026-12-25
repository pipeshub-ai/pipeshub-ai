"""The store move's fake document store holds and lets go as the held cut-over does, so the orchestrator's tests mean something."""
import pytest

from app.migrations.store_migrate.machine import Mode
from tests.support.store_migrate_fakes import EPOCH, Crash, Rig


async def test_an_online_freeze_holds_and_a_refused_flip_unfreezes_then_lets_go() -> None:
    r = Rig()
    docs = r.stages[0]
    await docs.freeze()
    assert (r.w.docs["fence"], r.w.docs["hold"]) == ("readonly", True)
    r.w.fault("docs", "flip", r.w.refuse_flip)
    with pytest.raises(RuntimeError):
        await docs.flip(7, 1)
    assert (r.w.docs["fence"], r.w.docs["hold"], r.w.flips_done) == ("active", False, 0)
    await docs.flip(7, 1)
    assert (r.w.docs["backend"], r.w.docs["epoch"], r.w.flips_done) == ("postgres", EPOCH, 1)


async def test_an_offline_freeze_holds_nothing_and_a_crash_is_not_an_exception() -> None:
    r = Rig(Mode.OFFLINE)
    await r.stages[0].freeze()
    assert r.w.docs["hold"] is False
    assert not issubclass(Crash, Exception)
