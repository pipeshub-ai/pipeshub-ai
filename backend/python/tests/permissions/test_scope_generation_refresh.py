"""A process that stays up follows the shared scope generation: it moves up to a generation a later start created, never down, and a pass keeps
the generation it began with.

Without that, a pod that started before another start moved the generation keeps the older one until it restarts, which a rolling update never
does: it reads every connector passed at the newer generation as not current, and its sweep starts that connector's full pass over.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from app.services.permissions import mode
from app.services.permissions.currency import app_is_current
from app.services.permissions.generation import (
    GENERATION_REFRESH_SECONDS,
    current_generation,
    follow_scope_generation,
    refresh_scope_generation,
)
from app.services.permissions.generation import (
    init_scope_generation as _init,
)
from app.services.permissions.scope_fields import (
    UNAVAILABLE_GENERATION,
    current_scope_generation,
    resolved_generation,
    set_resolved_generation,
)
from app.services.vector_db.scope_backfill import BACKFILL_KEYS, DONE, ScopeBackfill
from app.services.vector_db.scope_sweep import sweep_forever
from tests.support.embedding_config import another_process, config_service
from tests.support.log_capture import failure_line, logged_line

from .model import Mutation as M
from .stamp_world import ORG
from .test_scope_sweep import APP, row, swept

if TYPE_CHECKING:
    from collections.abc import Iterator

log = logging.getLogger("t.scope_generation")
ON, OFF = {"fields": "on"}, {}
MOVE = M("moved", "page:Handbook", "space:ALL", "space:ALL")


async def start(config: object, env: dict[str, str]) -> int | None:
    with patch.object(mode, "SCOPE_FIELDS_ON", env.get("fields") == "on"):
        return await _init(config, log, env)  # type: ignore[arg-type]


async def later_starts_move_the_store(config: object) -> int:
    """Another process starts with the fields off, then another with them on: the store's generation moves, and this process keeps the value it
    resolved (a start in this test sets the one process-wide value, so it is put back)."""
    held = resolved_generation()
    await start(another_process(config), OFF)  # type: ignore[arg-type]
    await start(another_process(config), ON)  # type: ignore[arg-type]
    set_resolved_generation(held)
    return await current_generation(config)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)
    set_resolved_generation(None)
    yield
    set_resolved_generation(None)


async def test_t1_a_running_process_moves_up_to_the_generation_a_later_start_created(caplog: pytest.LogCaptureFixture) -> None:
    a = config_service()
    assert await start(a, ON) == 1
    assert await later_starts_move_the_store(a) == 2
    assert current_scope_generation() == 1           # what the process holds until it follows
    with caplog.at_level(logging.INFO, logger=log.name):
        assert await refresh_scope_generation(a, log) == 2
    assert current_scope_generation() == 2
    line = logged_line(caplog.records, logging.INFO, "scope_generation.followed")
    assert (line.previous_generation, line.generation) == (1, 2)


async def test_t2_a_connector_passed_at_the_newer_generation_gets_no_new_full_pass_from_a_process_that_follows() -> None:
    a = config_service()
    await start(a, ON)
    await start(another_process(a), OFF)
    await start(another_process(a), ON)              # the store is at 2, and so is the process that back-fills next
    env, sweep, _ = await swept()                    # passed and current at 2
    assert env.graph.app_docs[APP][BACKFILL_KEYS["generation"]] == 2
    set_resolved_generation(1)                       # P1: started before the move and still holds 1
    assert not app_is_current(env.graph.app_docs[APP])
    rounds: list[Any] = []

    async def orgs() -> list[str]:
        return [ORG]

    async def no_wait(_: float) -> None:
        return None

    await sweep_forever(sweep, orgs, 0, log=log, rounds=1, sleep=no_wait, report=lambda org, rows: rounds.append(rows),  # type: ignore[arg-type]
                        refresh=lambda: refresh_scope_generation(a, log))
    assert row(rounds[0]).action == "idle"           # no full pass started over
    assert env.graph.app_docs[APP][BACKFILL_KEYS["generation"]] == 2
    assert app_is_current(env.graph.app_docs[APP]) and current_scope_generation() == 2


async def test_t3_a_refresh_never_lowers_the_generation_and_keeps_it_when_the_store_cannot_be_read(caplog: pytest.LogCaptureFixture) -> None:
    a = config_service()
    assert await start(a, ON) == 1
    set_resolved_generation(5)                       # above the store (a floor this process was given): the store's 1 does not lower it
    assert await refresh_scope_generation(a, log) == 5 and current_scope_generation() == 5
    await later_starts_move_the_store(a)

    async def down(*args: object, **kwargs: object) -> list[str]:
        raise ConnectionError("config store down SECRET-detail")

    a.list_keys_in_directory = down  # type: ignore[method-assign]
    set_resolved_generation(1)
    with caplog.at_level(logging.DEBUG, logger=log.name):
        assert await refresh_scope_generation(a, log) == 1
    assert current_scope_generation() == 1
    fields = failure_line(caplog.records, "scope_generation.refresh_failed", "unavailable", logging.WARNING, "SECRET-detail")
    assert fields["generation"] == 1


async def test_t3_a_process_with_the_fields_off_or_no_resolved_generation_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    a = config_service()
    await start(a, ON)
    await later_starts_move_the_store(a)             # the store is at 2
    for held in (None, UNAVAILABLE_GENERATION):      # never resolved, or resolved as unreadable: its stamps stay untrusted until it restarts
        set_resolved_generation(held)
        await refresh_scope_generation(a, log)
        assert resolved_generation() == held
    set_resolved_generation(1)
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", False)
    await refresh_scope_generation(a, log)
    assert resolved_generation() == 1


async def test_t4_a_pass_that_spans_a_move_records_the_generation_it_began_with_and_leaves_the_connector_not_current() -> None:
    a = config_service()
    assert await start(a, ON) == 1
    env, _, _ = await swept()
    await env.change((MOVE,), whole=True)            # a full pass is needed
    app = env.apps[0]
    moved: list[int] = []

    class MoveOnSecondPage:
        pages = 0

        async def reached(self, step: str, connector_id: str) -> None:
            if step != "backfill.page":
                return
            self.pages += 1
            if self.pages == 2 and not moved:
                moved.append(await later_starts_move_the_store(a))
                await refresh_scope_generation(a, log)

    backfill = ScopeBackfill(env.graph, env.vdb, env.loaded.locator, log, page_size=1, steps=MoveOnSecondPage())
    progress = await backfill.run_connector(ORG, app, restart=True)
    assert moved == [2] and current_scope_generation() == 2
    assert progress.state == DONE and progress.generation == 1
    assert env.graph.app_docs[app][BACKFILL_KEYS["generation"]] == 1
    assert not app_is_current(env.graph.app_docs[app])   # redone at 2 by the next pass


async def test_the_follower_refreshes_every_interval() -> None:
    a = config_service()
    await start(a, ON)
    await later_starts_move_the_store(a)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) > 1:
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        await follow_scope_generation(a, log, sleep=sleep)
    assert waits == [GENERATION_REFRESH_SECONDS] * 2 and current_scope_generation() == 2


async def test_a_service_follows_only_when_the_fields_are_on_and_its_generation_was_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.permissions import wiring

    started: list[str] = []

    def spawn(coro: Any, *, name: str | None = None, **kw: Any) -> Any:  # noqa: ANN401
        coro.close()
        started.append(str(name))
        return None

    monkeypatch.setattr("app.core.org_context.spawn_detached", spawn)
    monkeypatch.setattr(wiring, "_generation_follower", {"task": None})
    for answer, follows in ((None, False), (UNAVAILABLE_GENERATION, False), (3, True)):
        started.clear()

        async def init(config: object, logger: object, answer: int | None = answer, *, serving_switch: bool = True) -> int | None:
            return answer

        monkeypatch.setattr("app.services.permissions.generation.init_scope_generation", init)
        await wiring.register_scope_generation(config_service(), log)
        assert started == (["scope-generation"] if follows else []), answer
        started.clear()
        # A maintenance command never stops a follower, so it must not start one.
        await wiring.register_scope_generation(config_service(), log, serving_switch=False)
        assert started == [], answer


async def test_a_failed_read_answers_the_generation_an_overlapping_refresh_raised_it_to() -> None:
    """The periodic follower and a sweep round can refresh at once: one raises the process to 2 while the other's read waits, then fails."""
    import asyncio

    from app.services.permissions.scope_fields import raise_resolved_generation

    a = config_service()
    assert await start(a, ON) == 1
    at_gate, release = asyncio.Event(), asyncio.Event()

    async def slow_then_down(*args: object, **kwargs: object) -> list[str]:
        at_gate.set()
        await release.wait()
        raise ConnectionError("config store down")

    a.list_keys_in_directory = slow_then_down  # type: ignore[method-assign]
    waiting = asyncio.create_task(refresh_scope_generation(a, log))
    await asyncio.wait_for(at_gate.wait(), 5)
    assert raise_resolved_generation(2)          # the other refresh
    release.set()
    assert await waiting == 2 == current_scope_generation()


async def test_stopping_the_follower_cancels_it_and_a_second_stop_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each service stops the follower before it closes its configuration service; left running it would read a closed store every interval."""
    import asyncio

    from app.services.permissions import wiring

    monkeypatch.setattr(wiring, "_generation_follower", {"task": None})
    a = config_service()

    async def init(config: object, logger: object, *, serving_switch: bool = True) -> int:
        return 1

    monkeypatch.setattr("app.services.permissions.generation.init_scope_generation", init)
    await wiring.register_scope_generation(a, log)
    task = wiring._generation_follower["task"]
    assert task is not None and not task.done()
    await wiring.stop_scope_generation_follower()
    assert task.cancelled() and wiring._generation_follower["task"] is None
    await wiring.stop_scope_generation_follower()
    await asyncio.sleep(0)


@pytest.mark.parametrize("module", ["app/query_main.py", "app/indexing_main.py", "app/connectors_main.py"])
def test_each_service_stops_the_follower_before_it_closes_its_configuration_service(module: str) -> None:
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / module).read_text()
    stop = source.find("await stop_scope_generation_follower()")
    assert stop != -1, module
    assert stop < source.find("await config_service.close()", stop), module
