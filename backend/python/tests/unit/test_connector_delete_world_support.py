"""What the connector delete tests rest on: in ``tests/support/connector_delete_world.py`` a process that died writes nothing more, and a
value with a time to live is gone after it."""

from __future__ import annotations

import pytest

from tests.support.connector_delete_world import CREDENTIALS, Killed, World


async def test_a_process_that_died_writes_nothing_more_until_it_is_started_again() -> None:
    world = World(die_before=2)

    async def work() -> None:
        try:
            await world.settings.set_config("first", 1)
            await world.settings.set_config("second", 2)
        finally:
            await world.settings.set_config("clean-up", 3)

    with pytest.raises(Killed):
        await work()
    assert world.steps == ["settings: first"] and world.settings.stored() == [CREDENTIALS, "first"]

    await world.restart()
    await world.settings.set_config("later", 4)
    assert world.steps == ["settings: first", "settings: later"]


async def test_a_lease_nobody_renews_is_free_after_its_time() -> None:
    world = World()
    assert await world.settings.create_config_if_absent("lease", "a", ttl_seconds=120)
    world.now += 119_999
    assert not await world.settings.create_config_if_absent("lease", "b", ttl_seconds=120)
    world.now += 1
    assert await world.settings.create_config_if_absent("lease", "b", ttl_seconds=120)
