"""A confirmed connector delete ends, once, wherever the process stops: the connector is gone with nothing owed, or it is put
back whole and whoever asked is told so. The real request, handler, run and storage-release loop, on in-memory stores."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest

from app.connectors.services import connector_delete_request
from app.connectors.services.storage_release import (
    ASKED,
    DELETE_BEGUN,
    PENDING_DIRECTORY,
    PUT_BACK,
    ROWS_GONE,
    StorageReleaseIntentError,
    note_unconfirmed_delete,
    record_pending_storage_release,
)
from tests.support.connector_delete_world import (
    CONNECTOR,
    MINUTE_MS,
    ORG,
    USER,
    Killed,
    World,
    install,
    runs_end,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

NOT_REMOVED = "Sales could not be removed"
# To its owner and the people it is shared with. The route sends it when the request is sure, else the delete run does.
REMOVING = "Sales is being removed"


async def _life(world: World, *, lose_events: bool = False) -> None:
    """The person asks, the service works; when it dies it is started again, and lives on."""
    try:
        await world.ask()
        await world.live()
    except Killed:
        if lose_events:
            world.queue = [entry for entry in world.queue if entry[0] != "sync-events"]
        await world.restart()
        await world.live()


async def _stop_before_every_step(
    monkeypatch: pytest.MonkeyPatch, prepare: Callable[[World], None], *, connector_type: str = "Drive", lose_events: bool = False,
) -> list[tuple[str, World]]:
    """One life per step of an undisturbed one, stopped right before it. (the step it was stopped at, the world after)."""
    calm = World(connector_type=connector_type)
    prepare(calm)
    await _life(install(calm, monkeypatch))
    ended = []
    for n, step in enumerate(calm.steps, start=1):
        world = World(connector_type=connector_type, die_before=n)
        prepare(world)
        await _life(install(world, monkeypatch), lose_events=lose_events)
        assert world.die_before is None, f"never stopped before {n}: {step}"
        ended.append((f"{n}: {step}", world))
    return [("undisturbed", calm), *ended]


def _ended_well(world: World) -> str | None:
    """None, or what is wrong: exactly one of gone and back, nothing owed, and nobody told otherwise."""
    if world.owed():
        return f"still owed: {world.owed()}"
    if world.told.count(NOT_REMOVED) > 1 or world.told.count(REMOVING) > 1:
        return f"told {world.told}"
    if world.gone():
        return f"gone, but told {world.told}" if NOT_REMOVED in world.told else None
    if not world.untouched():
        return f"neither gone nor untouched: {world.app}, {world.records}, {world.groups}"
    return f"still there, but told {world.told}" if REMOVING in world.told and NOT_REMOVED not in world.told else None


@pytest.mark.parametrize("lose_events", [False, True])
async def test_a_stop_at_any_step_ends_with_the_connector_gone(monkeypatch: pytest.MonkeyPatch, lose_events: bool) -> None:
    lives = await _stop_before_every_step(monkeypatch, lambda _w: None, lose_events=lose_events)

    # What the stops cover: the request, the event, the graph delete batch by batch, and what follows it.
    names = [name.split(": ", 1)[-1] for name, _ in lives]
    for step in ("graph: status DELETING", "settings: storageRelease", "event: drive.delete", "graph: records deleted",
                 "graph: connector deleted", "event: deleteConnectorEmbeddings", "files released", "settings: storageRelease removed"):
        assert step in names
    assert {name: wrong for name, w in lives if (wrong := _ended_well(w))} == {}
    # Only a request that died before it marked anything leaves the connector.
    assert [name for name, w in lives if not w.gone()] == ["1: graph: status DELETING"]


@pytest.mark.parametrize("lose_events", [False, True])
async def test_the_editions_hook_runs_for_a_deleted_connector_wherever_the_delete_stops(
    monkeypatch: pytest.MonkeyPatch, lose_events: bool,
) -> None:
    called: dict[int, list[tuple[str, ...]]] = {}

    def prepare(world: World) -> None:
        calls = called.setdefault(id(world), [])

        async def hook(*ids: str) -> None:
            await world.step("the edition's hook", lambda: calls.append(ids))
        monkeypatch.setattr("app.edition_services.connector_deleted_hook", lambda _container: hook)

    lives = await _stop_before_every_step(monkeypatch, prepare, lose_events=lose_events)

    assert "the edition's hook" in lives[0][1].steps
    assert {name: called[id(w)] for name, w in lives if set(called[id(w)]) != ({(ORG, CONNECTOR)} if w.gone() else set())} == {}


async def test_a_delete_that_deleted_nothing_is_put_back_once_and_for_all_wherever_it_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every try of the first run is refused before it deletes anything."""
    lives = await _stop_before_every_step(monkeypatch, lambda w: setattr(w, "refusals", 3))

    calm = lives[0][1]
    assert calm.untouched() and calm.told == [NOT_REMOVED]
    assert (calm.app["status"], calm.app["isActive"], calm.parked) == (None, True, False)
    assert {name: wrong for name, w in lives if (wrong := _ended_well(w))} == {}
    back, gone = [n for n, w in lives if w.untouched()], [n for n, w in lives if w.gone()]
    assert len(back) > 5 and len(gone) > 5  # a stop before it was put back lets the next run delete it; after, none does
    # The world fails a graph delete that comes after the person was told; days later nothing has changed either.
    for _, world in lives:
        if world.untouched():
            deletes = world.graph_deletes
            await install(world, monkeypatch).live(minutes=2 * 24 * 60)
            assert world.untouched() and world.graph_deletes == deletes


@pytest.mark.parametrize(("part_ways", "refusals"), [(1, 0), (5, 0), (1, 5)])
async def test_a_delete_that_stopped_part_way_is_finished_and_never_put_back(
    monkeypatch: pytest.MonkeyPatch, part_ways: int, refusals: int,
) -> None:
    """(1, 5): the first try deletes the records, the later ones fail before they delete anything."""
    def prepare(world: World) -> None:
        world.part_ways, world.refusals = part_ways, 0
        if refusals:
            delete = world.graph.delete_connector_instance

            async def then_refused(**kwargs: str) -> dict:
                result = await delete(**kwargs)
                if world.graph_deletes == 1:
                    world.refusals = refusals
                return result
            world.graph.delete_connector_instance = then_refused

    lives = await _stop_before_every_step(monkeypatch, prepare)

    assert {name: wrong for name, w in lives if (wrong := _ended_well(w))} == {}
    assert [name for name, w in lives if not w.gone()] == ["1: graph: status DELETING"]
    assert not any(NOT_REMOVED in w.told for _, w in lives)


async def test_pushed_files_stay_with_a_connector_that_is_put_back_and_go_with_one_that_is_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(world: World) -> None:
        world.refusals = 3

    def files_stay_at_first(world: World) -> None:
        world.pushed_files_stay = 2

    for prepare in (refused, files_stay_at_first):
        lives = await _stop_before_every_step(monkeypatch, prepare, connector_type="Local Repository")
        assert {name: wrong for name, w in lives if (wrong := _ended_well(w))} == {}
        assert {name for name, w in lives if w.pushed_files is w.gone()} == set()


async def test_two_stops_in_one_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    calm = install(World(), monkeypatch)
    await _life(calm)
    wrong = {}
    for first in range(2, len(calm.steps) + 1):
        for second in range(1, len(calm.steps) + 1, 3):
            world = install(World(die_before=first), monkeypatch)
            with pytest.raises(Killed):
                await world.ask()
                await world.live()
            await world.restart()
            world.die_before = len(world.steps) + second
            try:
                await world.live()
            except Killed:
                await world.restart()
                await world.live()
            if not world.gone() or _ended_well(world):
                wrong[first, second] = _ended_well(world)
    assert wrong == {}


@pytest.mark.parametrize("status", ["SYNCING", "FULL_SYNCING", "QUEUED", "IDLE"])
@pytest.mark.parametrize("lose_events", [False, True])
async def test_a_sync_that_writes_its_status_over_the_mark_does_not_undo_the_delete(
    monkeypatch: pytest.MonkeyPatch, status: str, lose_events: bool,
) -> None:
    world = install(World(), monkeypatch)
    assert await world.ask()
    world.app["status"] = status
    if lose_events:
        world.queue.clear()
    marked_when_deleted: list[str] = []
    delete = world.graph.delete_connector_instance

    async def watched(**kwargs: str) -> dict:
        marked_when_deleted.append(world.app["status"])
        return await delete(**kwargs)
    world.graph.delete_connector_instance = watched

    await world.live()

    assert world.gone() and _ended_well(world) is None
    assert marked_when_deleted == ["DELETING"]  # so nobody reads its content while it goes


async def test_a_connector_marked_deleting_with_no_record_of_its_delete_is_found_and_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request died between the two, or an earlier version lost the delete event."""
    world = install(World(), monkeypatch)
    world.app |= {"status": "DELETING", "updatedAtTimestamp": world.now}

    world.now += 14 * MINUTE_MS
    assert await world.tick() == "idle"  # left to a delete event that may still wait in the queue
    world.now += 2 * MINUTE_MS
    world.refusals = 3
    assert await world.tick() == "started"
    # Nobody knows who asked, or what an earlier version deleted: it is not put back.
    assert world.app["status"] == "DELETING" and world.note()["attempts"] == 1

    await world.live()
    assert world.gone() and _ended_well(world) is None
    assert (world.told, world.told_to) == ([REMOVING], [[USER]])  # its request told nobody


async def test_a_delete_an_earlier_version_left_for_days_is_finished_without_a_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    world.app |= {"status": "DELETING", "updatedAtTimestamp": world.now - 2 * 24 * 60 * MINUTE_MS}
    await world.live()
    assert world.gone() and _ended_well(world) is None and world.told == []


async def test_a_delete_that_was_not_recorded_changes_nothing_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    world.settings.lose_writes = 1
    with pytest.raises(StorageReleaseIntentError):
        await world.ask()
    assert world.untouched() and world.queue == []

    world.app["status"] = "SYNCING"  # with a record, a status means that the delete is wanted
    await world.live()
    assert world.untouched() and world.graph_deletes == 0 and world.told == []

    assert await world.ask() is True
    await world.live()
    assert world.gone() and _ended_well(world) is None


async def test_a_delete_whose_record_is_stored_but_not_answered_is_under_way(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its person was told "failed", and the storage-release loop deleted the connector once a sync had given it a status."""
    world = install(World(), monkeypatch)
    world.settings.lose_answers = 1
    assert await world.ask() is True
    assert world.app["status"] == "DELETING" and world.note()["state"] == ASKED
    await world.live()
    assert world.gone() and _ended_well(world) is None


@pytest.mark.parametrize("arrived", [True, False], ids=["the record arrived", "it did not"])
@pytest.mark.parametrize("lose_events", [True, False], ids=["events lost", "events sent"])
async def test_a_delete_nobody_can_say_is_recorded_keeps_its_mark_and_ends(
    monkeypatch: pytest.MonkeyPatch, arrived: bool, lose_events: bool,
) -> None:
    world = install(World(), monkeypatch)
    write = world.settings._set

    async def last_write(key: str, value: object, ttl_seconds: int | None) -> bool:
        if arrived and not world.settings.away:
            await write(key, value, ttl_seconds)
        world.settings.away = True
        raise ConnectionError("no answer")

    world.settings._set = last_write
    assert await world.ask() is True
    assert world.app["status"] == "DELETING"
    world.settings.away, world.settings._set = False, write
    if lose_events:
        world.queue.clear()
    await world.live()
    assert world.gone() and _ended_well(world) is None


@pytest.mark.parametrize("marked", [True, False], ids=["the mark arrived", "it did not"])
async def test_a_request_whose_mark_was_not_answered_takes_it_back_before_it_fails(monkeypatch: pytest.MonkeyPatch, marked: bool) -> None:
    """Its person was told "failed", and the search for marks without a record deleted the connector later."""
    world = install(World(), monkeypatch)
    mark = world.graph.update_nodes_if

    async def no_answer(*args: object) -> list[str]:
        monkeypatch.setattr(world.graph, "update_nodes_if", mark)
        if marked:
            await mark(*args)
        raise ConnectionError("no answer")

    monkeypatch.setattr(world.graph, "update_nodes_if", no_answer)
    with pytest.raises(ConnectionError):
        await world.ask()
    await world.live()
    assert world.untouched() and world.graph_deletes == 0 and world.told == [] and world.owed() == []


@pytest.mark.parametrize("marked", [True, False], ids=["the mark arrived", "it did not"])
@pytest.mark.parametrize("lose_events", [True, False], ids=["events lost", "events sent"])
async def test_a_request_nobody_can_say_marked_the_connector_has_not_failed_and_its_status_tells(
    monkeypatch: pytest.MonkeyPatch, marked: bool, lose_events: bool,
) -> None:
    """The status of a removal is what its person sees: DELETING until it is gone, or anything else when it was not done.
    Everybody else hears of it only when it is really going."""
    world = install(World(), monkeypatch)
    world.app["createdBy"] = "owner"
    mark = world.graph.update_nodes_if

    async def last_answer(*args: object) -> list[str]:
        if marked:
            await mark(*args)
        world.graph_down = True
        raise ConnectionError("no answer")

    monkeypatch.setattr(world.graph, "update_nodes_if", last_answer)
    assert await world.ask() is None
    monkeypatch.setattr(world.graph, "update_nodes_if", mark)
    world.graph_down = False
    if lose_events:
        world.queue.clear()
    assert world.app["status"] == ("DELETING" if marked else "IDLE")
    await world.live()
    if marked:
        assert world.gone() and _ended_well(world) is None
        assert (world.told, world.told_to) == ([REMOVING], [["owner"]])
    else:
        assert world.untouched() and world.app["isActive"] is True and not world.parked and world.graph_deletes == 0
        assert world.told == []


async def test_a_delete_that_was_neither_recorded_nor_kept_its_mark_leaves_the_connector_turned_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings store did not answer the request, and a sync that was starting wrote its status over the mark."""
    world = install(World(), monkeypatch)
    write = world.settings._set

    async def away(*_: object) -> bool:
        raise ConnectionError("no answer")

    world.settings._set = away
    assert await world.ask() is True
    world.settings._set = write
    world.app["status"] = "SYNCING"
    await world.live()
    assert world.untouched() and world.app["isActive"] is True and not world.parked and world.graph_deletes == 0


@pytest.mark.parametrize("graph_away", [True, False], ids=["no answer", "another write touched the connector"])
async def test_a_request_that_cannot_take_its_mark_back_has_not_failed(monkeypatch: pytest.MonkeyPatch, graph_away: bool) -> None:
    """The mark alone is enough for the storage-release loop to delete the connector."""
    world = install(World(), monkeypatch)
    world.settings.lose_writes = 1

    async def not_taken_back(*_: object, **__: object) -> bool:
        if graph_away:
            raise ConnectionError("graph away")
        return False

    monkeypatch.setattr(world.graph, "update_node_fields_if_match", not_taken_back)
    assert await world.ask() is None
    await world.live()
    assert world.gone() and _ended_well(world) is None


async def test_a_delete_whose_event_cannot_be_sent_is_accepted_and_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    world.broker.down = True
    assert await world.ask() is True
    world.broker.down = False
    await world.live()
    assert world.gone() and _ended_well(world) is None


async def test_a_delete_nobody_runs_is_started_a_minute_after_it_was_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever runs one holds its lease, so only its event needs the time to arrive: after a restart it goes on at the first tick."""
    world = install(World(), monkeypatch)
    world.broker.down = True
    assert await world.ask()
    world.broker.down = False
    world.now += MINUTE_MS - 1
    assert await world.tick() == "idle" and world.graph_deletes == 0
    world.now += 1
    assert await world.tick() == "started" and world.gone()


async def test_an_outage_of_the_graph_is_waited_out_and_is_no_reason_to_put_the_connector_back(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    assert await world.ask()
    world.graph_down = True
    await world.consume()
    await runs_end()
    assert world.app["status"] == "DELETING" and world.told == [] and world.graph_deletes == 0
    assert world.note()["attempts"] == 1

    world.graph_down = False
    await world.live()
    assert world.gone() and _ended_well(world) is None


async def test_an_outage_right_after_the_last_refusal_does_not_put_the_connector_back(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    world.refusals = 3
    refuse = world.graph.delete_connector_instance

    async def then_down(**kwargs: str) -> dict:
        result = await refuse(**kwargs)
        world.graph_down = not world.refusals
        return result

    monkeypatch.setattr(world.graph, "delete_connector_instance", then_down)
    await world.delete()
    assert world.graph_deletes == 3 and world.app["status"] == "DELETING" and world.told == []

    monkeypatch.setattr(world.graph, "delete_connector_instance", refuse)
    world.graph_down = False
    await world.live()
    assert world.gone() and _ended_well(world) is None


@pytest.mark.parametrize("fails", [None, "refusals", "part_ways"], ids=["at once", "refused once", "stopped part way once"])
async def test_any_one_read_the_graph_does_not_answer_lets_nothing_go_before_the_rows(
    monkeypatch: pytest.MonkeyPatch, fails: str | None,
) -> None:
    """No answer is not "gone": what follows the graph rows would run on a connector that is still there."""
    def new_world(lost_read: int | None) -> World:
        world = install(World(), monkeypatch)
        world.graph.lost_read = lost_read
        if fails:
            setattr(world, fails, 1)
        return world

    calm = new_world(None)
    await _life(calm)
    wrong = {}
    for n in range(1, calm.graph.reads + 1):
        world = new_world(n)
        with contextlib.suppress(ConnectionError):  # the request itself had no answer
            await world.ask()
        await world.live()
        after = world.steps[:world.steps.index("graph: connector deleted")] if world.gone() else world.steps
        early = {"files released", "event: deleteConnectorEmbeddings", "event: deleteConnectorEntities"} & set(after)
        if early or _ended_well(world):
            wrong[n] = early, _ended_well(world)
    assert wrong == {}


async def test_a_put_back_that_another_write_overtook_is_not_told(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    world.refusals = 3
    write = world.graph.update_nodes_if

    async def overtaken(collection: str, updates: dict[str, dict], conditions: list) -> list[str]:
        if "toggleSeq" in updates[CONNECTOR]:
            world.app["toggleSeq"] = int(world.app.get("toggleSeq") or 0) + 5
        return await write(collection, updates, conditions)

    monkeypatch.setattr(world.graph, "update_nodes_if", overtaken)
    await world.delete()
    assert world.graph_deletes == 3 and world.told == [] and world.owed() == []


async def test_a_put_back_the_graph_does_not_take_is_done_later_and_told_once(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    world.refusals = 3
    assert await world.ask()
    write = world.graph.update_nodes_if

    async def refused(*_args: object, **_kwargs: object) -> list[str]:
        raise ConnectionError("graph takes no writes")

    world.graph.update_nodes_if = refused
    await world.consume()
    await runs_end()
    assert world.app["status"] == "DELETING" and world.told == [] and world.note()["state"] == PUT_BACK
    world.graph.update_nodes_if = write
    await world.live()
    assert world.untouched() and world.told == [NOT_REMOVED] and world.graph_deletes == 3


async def test_a_connector_is_put_back_though_a_starting_sync_wrote_over_the_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    world.refusals = 3
    refuse = world.graph.delete_connector_instance

    async def refused(*args: object, **kwargs: object) -> dict:
        world.app["status"] = "SYNCING"
        return await refuse(*args, **kwargs)

    monkeypatch.setattr(world.graph, "delete_connector_instance", refused)
    await world.delete()
    assert world.untouched() and world.app["isActive"] is True
    assert len(world.told) == 1 and world.owed() == []


@pytest.mark.parametrize("arrived", [False, True], ids=["it failed, and a sync wrote over the mark", "only its answer was lost"])
async def test_a_put_back_the_graph_did_not_answer_is_done_and_told_later(monkeypatch: pytest.MonkeyPatch, arrived: bool) -> None:
    world = install(World(), monkeypatch)
    world.refusals = 3
    update = world.graph.update_nodes_if

    async def no_answer(collection: str, updates_by_key: dict, conditions: list) -> list[str]:
        if "isActive" not in updates_by_key[CONNECTOR]:
            return await update(collection, updates_by_key, conditions)
        monkeypatch.setattr(world.graph, "update_nodes_if", update)
        if arrived:
            await update(collection, updates_by_key, conditions)
        else:
            world.app["status"] = "SYNCING"
        raise ConnectionError("no answer")

    monkeypatch.setattr(world.graph, "update_nodes_if", no_answer)
    await world.delete()
    assert world.note()["state"] == PUT_BACK and world.app["isActive"] is arrived and world.told == []
    await world.live()
    assert world.untouched() and world.app["isActive"] is True and not world.parked
    assert len(world.told) == 1 and world.owed() == []


async def test_a_put_back_that_did_not_settle_its_record_is_not_done_a_second_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector synced and was turned off since; the second put-back turned it on again and told its person again."""
    world = install(World(), monkeypatch)
    world.refusals = 3
    settle = world.settings.delete_config

    async def away(key: str) -> bool:
        return False if key.startswith(PENDING_DIRECTORY) else await settle(key)

    world.settings.delete_config = away
    await world.delete()
    assert world.untouched() and world.app["isActive"] is True and world.note()["state"] == PUT_BACK

    world.settings.delete_config = settle
    world.app |= {"status": "IDLE", "isActive": False}
    await world.live()
    assert (world.app["status"], world.app["isActive"]) == ("IDLE", False)
    assert len(world.told) == 1 and world.owed() == [] and world.graph_deletes == 3


@pytest.mark.parametrize("toggles", [None, 4], ids=["never toggled", "toggled before"])
async def test_the_switch_off_of_a_delete_does_not_outlive_its_put_back(monkeypatch: pytest.MonkeyPatch, toggles: int | None) -> None:
    """Handled only after the connector was put back, it turned it off for good and left its waiting files parked."""
    world = install(World(), monkeypatch)
    if toggles:
        world.app |= {"toggleSeq": toggles, "handedOffSeq": toggles}
    world.refusals, world.held = 3, {"appDisabled"}
    await world.delete()
    assert world.untouched() and world.app["isActive"] is True

    world.held.clear()
    await world.live()
    assert world.app["isActive"] is True and not world.parked
    assert world.app.get("handedOffSeq") == (toggles and world.app["toggleSeq"])

    # A later delete's own turns it off as ever.
    world.told.clear()
    assert await world.ask()
    await world.consume()
    assert world.parked
    await runs_end()
    assert world.gone()


async def test_an_event_that_comes_after_the_connector_was_put_back_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    assert await world.ask()
    again = list(world.queue)
    world.refusals = 3
    await world.live()
    assert world.told == [NOT_REMOVED]
    deletes = world.graph_deletes

    world.queue = again  # delivered a second time
    await world.live()
    assert world.untouched() and world.graph_deletes == deletes and world.owed() == []


async def test_a_connector_that_a_restored_graph_brings_back_in_the_middle_of_its_delete_is_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings were not restored, so they say that its rows are gone."""
    world = install(World(), monkeypatch)
    assert await world.ask()
    [key] = world.owed()
    world.values[key] = ({**world.values[key][0], "state": ROWS_GONE}, None)
    await world.live()
    assert world.gone() and world.owed() == []


async def test_a_connector_an_earlier_version_put_back_is_not_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its handler clears the status, leaves the record and asks for the event again."""
    world = install(World(), monkeypatch)
    assert await world.ask()
    world.app["status"] = None
    await world.live()
    assert world.untouched() and world.graph_deletes == 0 and world.owed() == []


async def test_a_delete_an_earlier_version_began_is_finished_and_not_put_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its handler records an entry of its own, without a state; what it already deleted is not known."""
    world = install(World(), monkeypatch)
    world.app["status"] = "DELETING"
    await record_pending_storage_release(world.settings, org_id=ORG, connector_id=CONNECTOR, now_ms=world.now)
    world.refusals = 3
    world.now += 14 * MINUTE_MS
    assert await world.tick() == "idle"  # it may still be running, and holds no lease in every version
    world.now += 2 * MINUTE_MS
    assert await world.tick() == "started"
    assert world.app["status"] == "DELETING" and world.told == [] and world.note()["state"] == DELETE_BEGUN

    await world.live()
    assert world.gone() and _ended_well(world) is None


@pytest.mark.parametrize("earlier", [DELETE_BEGUN, ROWS_GONE, None])
async def test_a_newer_request_never_makes_a_delete_that_has_begun_one_that_is_put_back(
    monkeypatch: pytest.MonkeyPatch, earlier: str | None,
) -> None:
    """A sync wrote over the mark while the first run was at it, and somebody asked again: that entry alone says nothing is gone.
    An entry without a state is an earlier version's, which may have removed something."""
    world = install(World(), monkeypatch)
    world.app["status"] = "DELETING"
    for state, at in ((earlier, world.now - 1), (ASKED, world.now)):
        await record_pending_storage_release(
            world.settings, org_id=ORG, connector_id=CONNECTOR, state=state, previousIsActive=True, now_ms=at,
        )
    world.refusals = 3
    world.now += 16 * MINUTE_MS
    assert await world.tick() == "started"
    assert world.graph_deletes == 3 and world.app["status"] == "DELETING" and world.told == []

    await world.live()
    assert world.gone() and _ended_well(world) is None


async def test_a_second_request_is_refused_while_the_first_one_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    assert [await world.ask(), await world.ask()] == [True, False]
    assert len(world.owed()) == 1


async def _allowed() -> None:
    """The last look at who uses the connector finds nobody."""


async def _refused() -> None:
    raise ValueError("an agent was given it")


@pytest.mark.parametrize("recheck", [_allowed, _refused])
async def test_a_request_with_a_last_check_deletes_only_what_that_check_allowed_wherever_it_stops(
    recheck: Callable[[], Awaitable[None]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def life(world: World) -> None:
        install(world, monkeypatch)
        try:
            with contextlib.suppress(ValueError):
                await world.ask(recheck)
            await world.live()
        except Killed:
            await world.restart()
            await world.live()

    calm = World()
    await life(calm)
    for n, step in enumerate(calm.steps, start=1):
        world = World(die_before=n)
        await life(world)
        confirmed = recheck is _allowed and n > calm.steps.index("settings: storageRelease") + 1
        assert world.gone() if confirmed else world.untouched() and world.told == [], f"{n}: {step}"
        assert _ended_well(world) is None
    assert calm.gone() is (recheck is _allowed)


async def test_what_a_refused_request_left_does_not_undo_a_newer_accepted_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first request's clean-up lands, but its answers are lost; the second marks the connector and is accepted meanwhile."""
    monkeypatch.setattr(connector_delete_request, "_CLEAR_RETRY_SECONDS", ())
    world = install(World(), monkeypatch)
    clear = world.graph.update_node_fields_if_match

    async def cleared_then_marked_again(*args: object) -> bool:
        await clear(*args)
        world.graph.update_node_fields_if_match = clear
        world.now += 1
        assert await world.ask(_allowed) is True
        world.now += 1
        raise ConnectionError("no answer")

    world.graph.update_node_fields_if_match = cleared_then_marked_again
    with pytest.raises(connector_delete_request.ConnectorLeftMarkedError):
        await world.ask(_refused)
    await world.live()
    assert world.gone() and _ended_well(world) is None


async def test_undoing_an_unconfirmed_mark_twice_keeps_what_an_admin_did_in_between(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process stops right after the mark is cleared; an admin turns the connector off before the next search."""
    world = install(World(), monkeypatch)
    await note_unconfirmed_delete(world.settings, ORG, CONNECTOR)
    world.app |= {"status": "DELETING", "updatedAtTimestamp": world.now - 16 * MINUTE_MS}
    await world.tick()
    assert world.untouched() and world.app["isActive"] is True
    world.app |= {"status": "IDLE", "isActive": False}
    await world.live()
    assert world.untouched() and world.app["isActive"] is False and world.app["status"] == "IDLE"


async def test_an_accepted_delete_whose_record_cannot_be_read_for_a_moment_is_not_undone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed read passes for a missing record unless the caller asks for the error."""
    world = install(World(), monkeypatch)
    assert await world.ask(_allowed) is True
    world.queue.clear()
    world.now += 16 * MINUTE_MS
    read = world.settings.get_config

    async def failing(key: str, default: object = None, **options: object) -> object:
        if not key.startswith(PENDING_DIRECTORY):
            return await read(key, default, **options)
        if options.get("raise_on_error"):
            raise ConnectionError("no answer")
        return default

    world.settings.get_config = failing
    await world.tick()
    assert world.app["status"] == "DELETING"
    world.settings.get_config = read
    await world.live()
    assert world.gone() and _ended_well(world) is None
