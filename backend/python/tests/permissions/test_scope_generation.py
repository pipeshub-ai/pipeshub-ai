"""The scope generation moves by itself: once per switch from off to on, however many processes start, and never for a deployment that
never turned the fields on."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.services.permissions import mode
from app.services.permissions.generation import (
    ENABLED_KEY,
    SERVING_DIR,
    SERVING_OFF_AT_KEY,
    current_generation,
)
from app.services.permissions.generation import (
    init_scope_generation as _init,
)
from app.services.permissions.scope_fields import (
    ENV_SCOPE_GENERATION,
    UNAVAILABLE_GENERATION,
    ScopeFields,
    current_scope_generation,
    set_resolved_generation,
)
from tests.support.embedding_config import another_process, config_service
from tests.support.log_capture import assert_event_absent, logged_line

if TYPE_CHECKING:
    from collections.abc import Iterator

log = logging.getLogger("t")
#: A process of a release with the fields on, and one of an older release, where they were off unless asked for: both still meet one shared
#: state during an upgrade or a roll-back.
ON, OFF = {"fields": "on"}, {}


async def init_scope_generation(config: object, logger: logging.Logger, env: dict[str, str]) -> int | None:
    with patch.object(mode, "SCOPE_FIELDS_ON", env.get("fields") == "on"):
        return await _init(config, logger, env)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    set_resolved_generation(None)
    yield
    set_resolved_generation(None)


async def test_on_off_on_across_two_processes_bumps_once_per_switch() -> None:
    a = config_service()
    b = another_process(a)
    assert await init_scope_generation(a, log, ON) == 1
    assert await init_scope_generation(b, log, ON) == 1  # a second process that starts with it on bumps nothing
    assert await init_scope_generation(a, log, OFF) is None
    assert await a.get_config(ENABLED_KEY, use_cache=False) is False
    assert await current_generation(b) == 1  # off moves nothing
    assert await init_scope_generation(b, log, ON) == 2  # off to on: one bump
    assert await init_scope_generation(a, log, ON) == 2
    assert current_scope_generation() == 2


async def test_processes_starting_together_bump_once() -> None:
    a = config_service()
    procs = [another_process(a) for _ in range(6)]
    got = await asyncio.gather(*(init_scope_generation(p, log, ON) for p in procs))
    assert got == [1] * 6 and await current_generation(a) == 1
    await init_scope_generation(procs[0], log, OFF)
    got = await asyncio.gather(*(init_scope_generation(p, log, ON) for p in procs))
    assert got == [2] * 6 and await current_generation(a) == 2


async def test_a_deployment_that_never_enabled_the_fields_writes_nothing() -> None:
    a = config_service()
    assert await init_scope_generation(a, log, OFF) is None
    assert a.store.store == {}
    assert current_scope_generation() == 0


async def test_the_env_value_is_only_a_floor_that_forces_a_bump() -> None:
    a = config_service()
    assert await init_scope_generation(a, log, {**ON, ENV_SCOPE_GENERATION: "7"}) == 7
    assert await init_scope_generation(another_process(a), log, {**ON, ENV_SCOPE_GENERATION: "3"}) == 7  # lower: ignored


async def test_an_unreadable_state_makes_the_stamps_of_this_process_untrusted() -> None:
    a = config_service()

    async def down(*args: object, **kwargs: object) -> None:
        raise RuntimeError("config store down")

    a.get_config = down  # type: ignore[method-assign]
    assert await init_scope_generation(a, log, ON) == UNAVAILABLE_GENERATION
    assert not ScopeFields.container().trusted


async def test_a_stamp_of_the_generation_before_the_last_enable_is_not_trusted() -> None:
    a = config_service()
    await init_scope_generation(a, log, ON)
    old = ScopeFields.container().to_payload()
    assert ScopeFields.from_payload(old).trusted
    await init_scope_generation(a, log, OFF)
    await init_scope_generation(another_process(a), log, ON)
    assert not ScopeFields.from_payload(old).trusted and ScopeFields.container().trusted


async def test_a_process_that_starts_after_another_created_the_generation_but_before_it_recorded_enabled_creates_nothing_new() -> None:
    """The interleaving that used to make two generations: A has created generation 1 and not yet recorded enabled=True when B reads."""
    a = config_service()
    b = another_process(a)
    at_gate, release = asyncio.Event(), asyncio.Event()
    real_update = a.update_config

    async def gated(key: str, *args: object, **kwargs: object) -> object:
        if key == ENABLED_KEY:
            at_gate.set()
            await release.wait()
        return await real_update(key, *args, **kwargs)  # type: ignore[arg-type]

    a.update_config = gated  # type: ignore[method-assign]
    first = asyncio.create_task(init_scope_generation(a, log, ON))
    await asyncio.wait_for(at_gate.wait(), 5)
    assert await current_generation(b) == 1 and await b.get_config(ENABLED_KEY, use_cache=False) is not True
    second = await init_scope_generation(b, log, ON)
    release.set()
    assert (await first, second) == (1, 1) and await current_generation(a) == 1


SERVING = {**ON, "ACL_FILTER_MODE": "scopes"}


async def test_processes_starting_together_with_the_default_scopes_move_the_generation_once_and_again_after_off_then_on() -> None:
    """The deployment's default switched to `scopes` (fields already on) is a cutover of its own: a pass that started before it may predate the
    end of a rollout. However many processes start with it, the generation moves once; a later start moves nothing; off then on moves it again."""
    a = config_service()
    assert await init_scope_generation(a, log, ON) == 1
    procs = [another_process(a) for _ in range(6)]
    assert await asyncio.gather(*(init_scope_generation(p, log, SERVING) for p in procs)) == [2] * 6
    assert await current_generation(a) == 2 and await a.list_keys_in_directory(SERVING_DIR) == [f"{SERVING_DIR}1"]
    assert await init_scope_generation(another_process(a), log, SERVING) == 2      # a later start
    assert await init_scope_generation(procs[0], log, ON) == 2                    # the default back to legacy moves nothing
    assert await asyncio.gather(*(init_scope_generation(p, log, SERVING) for p in procs)) == [3] * 6
    assert await current_generation(a) == 3


async def test_a_crash_between_the_serving_record_and_its_generation_is_finished_by_the_next_start() -> None:
    a = config_service()
    await init_scope_generation(a, log, ON)
    await a.create_config_if_absent(f"{SERVING_DIR}1", {"generation": 2})      # recorded, generation 2 never created
    assert await init_scope_generation(another_process(a), log, SERVING) == 2


async def test_a_warning_from_each_start_that_turned_the_fields_on_with_the_default_scopes_and_none_later(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Image and default changed in one upgrade: the pass after it may predate the rollout's end, which no generation can cover."""
    from app import platform_events

    seen: list[str] = []
    unsubscribe = platform_events.on("permission.serving.switched_on_with_fields", lambda name, payload: seen.append(name))
    try:
        a = config_service()
        procs = [a, *(another_process(a) for _ in range(3))]
        await asyncio.gather(*(init_scope_generation(p, log, SERVING) for p in procs))      # one upgrade did both
        assert seen and set(seen) == {"permission.serving.switched_on_with_fields"}
        warned = len(seen)
        b = config_service()
        await init_scope_generation(b, log, ON)
        caplog.clear()
        await init_scope_generation(another_process(b), log, SERVING)                        # the default switched in a later upgrade
        await init_scope_generation(another_process(b), log, {**SERVING})                    # a later start
        assert len(seen) == warned
        assert_event_absent(caplog.records, "scope_generation.serving_on_with_fields")
    finally:
        unsubscribe()


async def test_the_start_that_turned_the_fields_on_warns_when_another_process_created_the_serving_record() -> None:
    """A turns the fields on; B, starting while A is between that and its serving step, creates the serving record. A did both in one start
    and warns, whoever created the record."""
    from app import platform_events

    seen: list[str] = []
    unsubscribe = platform_events.on("permission.serving.switched_on_with_fields", lambda name, payload: seen.append(name))
    a = config_service()
    b = another_process(a)
    at_gate, release = asyncio.Event(), asyncio.Event()
    real_list = a.list_keys_in_directory

    async def gated(directory: str, *args: object, **kwargs: object) -> object:
        if directory == SERVING_DIR and not release.is_set():
            at_gate.set()
            await release.wait()
        return await real_list(directory, *args, **kwargs)  # type: ignore[arg-type]

    a.list_keys_in_directory = gated  # type: ignore[method-assign]
    try:
        first = asyncio.create_task(init_scope_generation(a, log, SERVING))
        await asyncio.wait_for(at_gate.wait(), 5)
        await init_scope_generation(b, log, SERVING)
        assert await b.list_keys_in_directory(SERVING_DIR) == [f"{SERVING_DIR}1"]
        before = len(seen)
        release.set()
        await first
        assert len(seen) == before + 1                  # A's own warning, whether or not B warned
    finally:
        release.set()
        unsubscribe()


async def test_a_start_that_stops_between_the_serving_record_and_its_warning_leaves_the_warning_to_the_next_start(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app import platform_events

    seen: list[str] = []
    unsubscribe = platform_events.on("permission.serving.switched_on_with_fields", lambda name, payload: seen.append(name))
    a = config_service()
    real_get = a.get_config

    async def stops_after_the_record(key: str, *args: object, **kwargs: object) -> object:
        if key == f"{SERVING_DIR}1":
            raise RuntimeError("process stopped")
        return await real_get(key, *args, **kwargs)  # type: ignore[arg-type]

    a.get_config = stops_after_the_record  # type: ignore[method-assign]
    try:
        assert await init_scope_generation(a, log, SERVING) == UNAVAILABLE_GENERATION
        assert await another_process(a).list_keys_in_directory(SERVING_DIR) == [f"{SERVING_DIR}1"] and not seen
        caplog.clear()
        assert await init_scope_generation(another_process(a), log, SERVING) == 2
        assert seen == ["permission.serving.switched_on_with_fields"]
        logged_line(caplog.records, logging.WARNING, "scope_generation.serving_on_with_fields")
    finally:
        unsubscribe()


async def test_a_second_switch_off_is_recorded_and_the_start_that_records_it_keeps_a_usable_generation() -> None:
    """The switch-off record already exists from the first cycle; replacing it must not fail the start (a failed start runs with
    `UNAVAILABLE_GENERATION`, so none of its stamps is ever trusted)."""
    a = config_service()
    assert await init_scope_generation(a, log, ON) == 1
    assert await init_scope_generation(another_process(a), log, SERVING) == 2
    assert await init_scope_generation(another_process(a), log, ON) == 2
    assert await init_scope_generation(another_process(a), log, SERVING) == 3
    assert await init_scope_generation(another_process(a), log, ON) == 3
    assert (await a.get_config(SERVING_OFF_AT_KEY, use_cache=False))["cycle"] == 2
    assert await init_scope_generation(another_process(a), log, SERVING) == 4


async def test_a_slow_start_with_the_default_off_cannot_lower_a_newer_switch_off_record() -> None:
    """A legacy start lists the cycles, then stalls; meanwhile the default goes on and off again and cycle 2's switch-off is recorded. A's write
    must not put back cycle 1, or the next `scopes` start would reuse cycle 2 instead of opening cycle 3."""
    a = config_service()
    assert await init_scope_generation(a, log, ON) == 1
    assert await init_scope_generation(another_process(a), log, SERVING) == 2       # cycle 1
    slow = another_process(a)
    at_gate, release = asyncio.Event(), asyncio.Event()
    real_get = slow.get_config

    async def gated(key: str, *args: object, **kwargs: object) -> object:
        value = await real_get(key, *args, **kwargs)  # type: ignore[arg-type]
        if key == SERVING_OFF_AT_KEY and not release.is_set():
            at_gate.set()
            await release.wait()
        return value

    slow.get_config = gated  # type: ignore[method-assign]
    stalled = asyncio.create_task(init_scope_generation(slow, log, ON))
    try:
        await asyncio.wait_for(at_gate.wait(), 5)
        assert await init_scope_generation(another_process(a), log, ON) == 2         # cycle 1 off
        assert await init_scope_generation(another_process(a), log, SERVING) == 3    # cycle 2
        assert await init_scope_generation(another_process(a), log, ON) == 3         # cycle 2 off
    finally:
        release.set()
    await stalled
    assert (await a.get_config(SERVING_OFF_AT_KEY, use_cache=False))["cycle"] == 2
    assert await init_scope_generation(another_process(a), log, SERVING) == 4


async def test_a_legacy_start_between_two_scopes_starts_opens_a_second_cycle_and_the_first_cycles_stamps_stay_untrusted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The last start decides: a start with the default off (an old-value pod restarting inside the rollout) records the switch as off, so the
    next `scopes` start opens a new cycle and moves the generation once more. Accepted: it costs one more pass over every connector, never trust
    in a stamp of the earlier cycle. The two info lines tell an operator why every connector was passed again."""
    a = config_service()
    assert await init_scope_generation(a, log, ON) == 1
    with caplog.at_level(logging.INFO, logger=log.name):
        assert await init_scope_generation(another_process(a), log, SERVING) == 2
        first_cycle = ScopeFields.container().to_payload()
        assert await init_scope_generation(another_process(a), log, ON) == 2      # the default off: recorded, nothing moved
        assert await init_scope_generation(another_process(a), log, SERVING) == 3
    assert sorted(await a.list_keys_in_directory(SERVING_DIR)) == [f"{SERVING_DIR}1", f"{SERVING_DIR}2"]
    assert current_scope_generation() == 3
    assert not ScopeFields.from_payload(first_cycle).trusted and ScopeFields.container().trusted
    assert logged_line(caplog.records, logging.INFO, "scope_generation.serving_cycle_created", "cycle=1", "generation=2").cycle == 1
    assert logged_line(caplog.records, logging.INFO, "scope_generation.serving_off_recorded", "cycle=1").cycle == 1
    assert logged_line(caplog.records, logging.INFO, "scope_generation.serving_cycle_created", "cycle=2", "generation=3").generation == 3


async def test_a_cycle_opened_while_the_previous_cycle_has_not_created_its_generation_yet_gets_a_newer_one() -> None:
    """A starts cycle 1 (record: generation 2) and stalls before creating generation 2; a legacy start closes cycle 1 and B opens cycle 2.
    Cycle 2 must not take generation 2 as well, or the off then on between them would move nothing."""
    a = config_service()
    assert await init_scope_generation(a, log, ON) == 1
    slow = another_process(a)
    at_gate, release = asyncio.Event(), asyncio.Event()
    real_get = slow.get_config

    async def gated(key: str, *args: object, **kwargs: object) -> object:
        if key == f"{SERVING_DIR}1" and not release.is_set():
            at_gate.set()
            await release.wait()
        return await real_get(key, *args, **kwargs)  # type: ignore[arg-type]

    slow.get_config = gated  # type: ignore[method-assign]
    stalled = asyncio.create_task(init_scope_generation(slow, log, SERVING))
    try:
        await asyncio.wait_for(at_gate.wait(), 5)
        assert await current_generation(a) == 1
        await init_scope_generation(another_process(a), log, ON)                 # cycle 1 off
        b = await init_scope_generation(another_process(a), log, SERVING)        # cycle 2
    finally:
        release.set()
    await stalled
    first = (await a.get_config(f"{SERVING_DIR}1", use_cache=False))["generation"]
    second = (await a.get_config(f"{SERVING_DIR}2", use_cache=False))["generation"]
    assert second > first and b == second == await current_generation(a)


async def test_a_maintenance_command_neither_records_the_default_as_off_nor_opens_a_cycle() -> None:
    """A run of `scope_projection` or `record_index_backfill` with `ACL_FILTER_MODE` unset, after the services all started with `scopes`."""
    a = config_service()
    assert await init_scope_generation(a, log, ON) == 1
    assert await init_scope_generation(another_process(a), log, SERVING) == 2
    with patch.object(mode, "SCOPE_FIELDS_ON", True):
        assert await _init(another_process(a), log, {}, serving_switch=False) == 2
    assert await a.get_config(SERVING_OFF_AT_KEY, use_cache=False) is None
    assert await init_scope_generation(another_process(a), log, SERVING) == 2
    assert await a.list_keys_in_directory(SERVING_DIR) == [f"{SERVING_DIR}1"]
