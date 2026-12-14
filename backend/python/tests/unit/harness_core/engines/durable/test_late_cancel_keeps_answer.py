"""A stop that lands after the engine's last cancel check, before its Complete: Node refuses that commit (SL-05).

The run ends ``cancelled`` as any stop does, its progress closed as cancelled, never ``failed`` with
``commit_rejected`` and the stop lost."""

from __future__ import annotations

from typing import Any

from harness_core.testing.engines.durable import EngineWorld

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
