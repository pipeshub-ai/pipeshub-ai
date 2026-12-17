"""A stop that lands after the engine's last cancel check, before its Complete: Node refuses that commit (SL-05).

The run ends ``cancelled`` as any stop does, its progress closed as cancelled, never ``failed`` with
``commit_rejected`` and the stop lost."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from harness_core.engines.durable.kernel import _EngineAttemptRun
from harness_core.testing.engines.durable import EngineWorld

if TYPE_CHECKING:
    import pytest

RUN = "run-late-cancel"


async def test_a_stop_after_the_last_check_ends_the_engine_run_cancelled() -> None:
    world = EngineWorld()
    world.admit(RUN, "say the Q3 plan")
    commit = world.journal.commit
    asked = False

    async def late_stop(request: Any) -> Any:  # noqa: ANN401
        nonlocal asked
        if getattr(request.transition, "kind", None) == "complete" and not asked:
            asked = True
            world.journal.request_cancel(RUN)
        return await commit(request)

    world.journal.commit = late_stop  # type: ignore[method-assign]
    done = await world.attempt(RUN)
    assert asked
    assert done.status == "cancelled"
    assert "run.failed" not in world.types(RUN)
    assert "commit_rejected" not in str(world.events(RUN))
    finished = [e.data for e in world.events(RUN) if e.data.get("kind") == "finished"]
    assert [f["data"] for f in finished] == [{"success": False, "reason": "cancelled"}], finished


async def test_a_failed_late_stop_check_ends_failed_once_never_cancelled_after_the_runtime_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The re-read after the refusal fails: the run fails with commit_rejected, as before, and is not checked again
    once the runtime closed (where a found stop would end it without closing its progress or dropping its drafts)."""
    world = EngineWorld()
    world.admit(RUN, "say the Q3 plan")
    commit = world.journal.commit
    refused = False

    async def late_stop(request: Any) -> Any:  # noqa: ANN401
        nonlocal refused
        if getattr(request.transition, "kind", None) == "complete" and not refused:
            refused = True
            world.journal.request_cancel(RUN)
        return await commit(request)

    sync = _EngineAttemptRun.sync
    failed_once = False

    async def flaky_sync(self: _EngineAttemptRun) -> None:
        nonlocal failed_once
        if refused and not failed_once:
            failed_once = True
            raise RuntimeError("journal read failed")
        await sync(self)

    world.journal.commit = late_stop  # type: ignore[method-assign]
    monkeypatch.setattr(_EngineAttemptRun, "sync", flaky_sync)
    done = await world.attempt(RUN)
    assert failed_once
    assert done.status == "failed"
    assert "commit_rejected" in str(world.events(RUN))
