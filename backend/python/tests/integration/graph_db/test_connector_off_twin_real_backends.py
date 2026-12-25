"""A connector that is off, on a real Neo4j and a real ArangoDB: hidden twins on every read path (``connector_off_twin_support``).

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from tests.integration.graph_db.connector_off_twin_support import (
    ARMS,
    World,
    check_a_crash_between_the_statement_and_the_publish_is_finished_by_the_next_scan,
    check_a_failed_mark_sends_no_app_disabled_event,
    check_a_failed_notice_keeps_the_marker_for_the_next_scan,
    check_a_failed_revoked_mark_is_struck_again,
    check_a_failed_take_back_is_retried_by_the_scan,
    check_a_lagging_consumer_hears_one_switch_off,
    check_a_retried_on_clears_only_after_a_recorded_handoff,
    check_a_switch_off_whose_process_died_at_the_publish_is_told_by_a_later_scan,
    check_a_reverted_off_restores_a_handoff_only_for_the_state_it_read,
    check_a_sign_in_before_the_direct_write_leaves_it_on_and_tells_no_one,
    check_a_sign_in_between_mark_and_switch_off_keeps_it_signed_in,
    check_a_sign_in_between_the_stop_and_the_scan_gets_no_late_notice,
    check_a_sign_in_between_the_scan_read_and_its_finish_stops_nothing,
    check_a_take_back_between_mark_and_switch_off_leaves_it_on_and_struck_again,
    check_a_take_back_racing_a_whole_switch_off_never_leaves_it_off_without_a_mark,
    check_admin_off_mark_is_compare_and_set,
    check_admin_off_then_policy_change,
    check_reconnect,
    check_revoked_mark_is_set_once,
    check_state,
    check_two_scanners_finish_an_unfinished_switch_off_once,
    check_two_scanners_tell_an_owed_switch_off_once,
    states,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(params=["neo4j", "arango"])
async def arm_world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[[str], Awaitable[World]]]:
    """Builds a seeded world for one arm of the gate on the store this case runs on."""
    from tests.integration.real_graph import (
        backend_unavailable,
        connect_arango,
        connect_neo4j,
    )

    log = logging.getLogger("connector-off-twin-it")
    async with contextlib.AsyncExitStack() as cleanup:
        async def connect() -> Any:  # noqa: ANN401
            try:
                graph = await (connect_neo4j(log, monkeypatch) if request.param == "neo4j" else connect_arango(log, "connector_off_twin_it"))
            except Exception as exc:
                backend_unavailable(request.param, exc)
            if (disconnect := getattr(graph, "disconnect", None)) is not None:
                cleanup.push_async_callback(disconnect)
            return graph
        graph = await connect()

        async def build(arm: str) -> World:
            w = World(graph, f"org-off-{uuid.uuid4().hex[:10]}", arm)
            await w.seed(cleanup)
            return w
        build.connect = connect  # type: ignore[attr-defined]  # a second process's own connection to the same store
        yield build


@pytest.fixture
async def world(arm_world: Callable[[str], Awaitable[World]]) -> World:
    return await arm_world("gated")


@pytest.mark.parametrize("state", list(states(0)))
async def test_an_off_connector_is_served_or_hidden_on_every_path(world: World, state: str) -> None:
    await check_state(world, state)


@pytest.mark.parametrize("arm", [a for a in ARMS if a != "gated"])
@pytest.mark.parametrize("state", ["hide_admin_off", "keep_admin_off", "hide_revoked_over_24h", "hide_config_save_off"])
async def test_each_arm_of_the_gate_hides_an_off_connector(arm_world: Callable[[str], Awaitable[World]], arm: str, state: str) -> None:
    """The linked (AUTHENTICATED_AS) and limited (to the creator, to the org) arms each test the off state themselves: reverting either one fails its twin."""
    await check_state(await arm_world(arm), state)


async def test_a_reconnected_connector_is_served_again(world: World) -> None:
    await check_reconnect(world)


async def test_a_changed_setting_takes_effect_at_the_next_read(world: World) -> None:
    await check_admin_off_then_policy_change(world)


async def test_the_revoked_time_is_set_once_by_the_store(world: World) -> None:
    await check_revoked_mark_is_set_once(world)


async def test_a_failed_revoked_mark_is_struck_again_by_the_next_scan(world: World) -> None:
    await check_a_failed_revoked_mark_is_struck_again(world)


@pytest.mark.parametrize("turned_on_meanwhile", [True, False])
async def test_an_admin_off_marks_only_a_connector_still_off(world: World, turned_on_meanwhile: bool) -> None:
    await check_admin_off_mark_is_compare_and_set(world, turned_on_meanwhile=turned_on_meanwhile)


async def test_a_failed_mark_sends_no_app_disabled_event(world: World) -> None:
    await check_a_failed_mark_sends_no_app_disabled_event(world)


async def test_a_sign_in_between_the_mark_and_the_switch_off_keeps_it_signed_in(world: World) -> None:
    await check_a_sign_in_between_mark_and_switch_off_keeps_it_signed_in(world)


async def test_a_failed_take_back_of_a_strikes_mark_is_retried_by_the_scan(world: World) -> None:
    await check_a_failed_take_back_is_retried_by_the_scan(world)


async def test_a_retried_on_clears_the_marker_only_after_a_recorded_handoff(world: World) -> None:
    await check_a_retried_on_clears_only_after_a_recorded_handoff(world)


async def test_a_take_back_between_mark_and_switch_off_leaves_it_on_and_struck_again(world: World) -> None:
    await check_a_take_back_between_mark_and_switch_off_leaves_it_on_and_struck_again(world)


@pytest.mark.parametrize("bus", [True, False])
async def test_a_take_back_racing_a_whole_switch_off_never_leaves_it_off_without_a_mark(world: World, bus: bool) -> None:
    await check_a_take_back_racing_a_whole_switch_off_never_leaves_it_off_without_a_mark(world, bus=bus)


async def test_a_sign_in_before_the_direct_write_leaves_it_on_and_tells_no_one(world: World) -> None:
    await check_a_sign_in_before_the_direct_write_leaves_it_on_and_tells_no_one(world)


async def test_a_crash_between_the_statement_and_the_publish_is_finished_by_the_next_scan(world: World) -> None:
    await check_a_crash_between_the_statement_and_the_publish_is_finished_by_the_next_scan(world)


async def test_a_reverted_off_restores_a_handoff_only_for_the_state_it_read(world: World) -> None:
    await check_a_reverted_off_restores_a_handoff_only_for_the_state_it_read(world)


async def test_a_sign_in_between_the_scan_read_and_its_finish_stops_nothing(world: World) -> None:
    await check_a_sign_in_between_the_scan_read_and_its_finish_stops_nothing(world)


async def test_a_lagging_consumer_hears_one_switch_off(world: World) -> None:
    await check_a_lagging_consumer_hears_one_switch_off(world)


@pytest.mark.parametrize("bus", [True, False])
async def test_two_scanners_finish_an_unfinished_switch_off_once(arm_world: Callable[[str], Awaitable[World]], world: World, bus: bool) -> None:
    await check_two_scanners_finish_an_unfinished_switch_off_once(world, bus=bus, graph_b=await arm_world.connect())  # type: ignore[attr-defined]


async def test_a_switch_off_whose_process_died_at_the_publish_is_told_by_a_later_scan(world: World) -> None:
    await check_a_switch_off_whose_process_died_at_the_publish_is_told_by_a_later_scan(world)


async def test_a_sign_in_between_the_stop_and_the_scan_gets_no_late_notice(world: World) -> None:
    await check_a_sign_in_between_the_stop_and_the_scan_gets_no_late_notice(world)


async def test_a_failed_notice_keeps_the_marker_for_the_next_scan(world: World) -> None:
    await check_a_failed_notice_keeps_the_marker_for_the_next_scan(world)


async def test_two_scanners_tell_an_owed_switch_off_once(arm_world: Callable[[str], Awaitable[World]], world: World) -> None:
    await check_two_scanners_tell_an_owed_switch_off_once(world, graph_b=await arm_world.connect())  # type: ignore[attr-defined]
