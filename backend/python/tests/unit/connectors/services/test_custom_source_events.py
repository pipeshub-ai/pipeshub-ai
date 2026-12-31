"""A custom source and the events of the connectors: its delete, which leaves its files, rows and access to
``SourceRemovalTask`` and does so wherever it stops, and a sync, which it has none of. The delete runs on the in-memory
stores of ``connector_delete_world``; what the removal does to a real store is in ``source_removal_cases``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.services import storage_release
from app.connectors.services.event_service import EventService
from app.connectors.sources.custom_source import removal
from tests.support.connector_delete_world import (
    CONNECTOR,
    ORG,
    Killed,
    World,
    install,
    runs_end,
)
from tests.unit.connectors.services.test_connector_delete_stops import (
    _ended_well,
    _stop_before_every_step,
)

if TYPE_CHECKING:
    from app.services.janitor.task import BatchResult

SOURCE = "Custom Source"


class Leftovers:
    """The files, rows and access of the world's source, and the task that removes them."""

    def __init__(self, world: World) -> None:
        self.w = world
        self.data = self.access = True
        self.made = removal.SourceRemoval(
            world.graph, AsyncMock(), self._remove_access, AsyncMock(), rows=MagicMock(), now_ms=lambda: world.now,
        )
        self.made.remove_data = self._remove_data

    async def _remove_data(self, org_id: str, connector_id: str, _until: float, **_: object) -> None:
        assert (org_id, connector_id) == (ORG, CONNECTOR)
        assert self.w.app is None, "removed while the source is there"
        self.data = False

    async def _remove_access(self, org_id: str, connector_id: str) -> None:
        assert (org_id, connector_id) == (ORG, CONNECTOR)
        assert self.w.app is None, "removed while the source is there"
        self.access = False

    @property
    def whole(self) -> bool:
        return self.data and self.access

    @property
    def gone(self) -> bool:
        return not self.data and not self.access

    async def task(self) -> BatchResult:
        self.w.now += removal.RETRY_CAP_MS  # whatever was put off is due
        return await removal.SourceRemovalTask(self.made).run_batch(SimpleNamespace(
            raw_config_service=self.w.settings, graph_provider=self.w.graph, now_ms=self.w.now, dry_run=False,
            logger=removal.logger,
        ))

    async def owed(self) -> list[dict[str, Any]]:
        return await removal._INTENTS.list(self.w.settings)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install(World(connector_type=SOURCE), monkeypatch)


async def test_the_removal_is_owed_before_a_row_goes(world: World) -> None:
    owed: list[int] = []
    delete, left = world.graph.delete_connector_instance, Leftovers(world)

    async def watched(**kwargs: str) -> dict[str, Any]:
        owed.append(len(await left.owed()))
        return await delete(**kwargs)

    world.graph.delete_connector_instance = watched
    await world.delete()
    assert owed == [1]
    assert world.gone()


async def test_a_connector_of_another_type_owes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    world = install(World(), monkeypatch)
    await world.delete()
    assert world.gone()
    assert await Leftovers(world).owed() == []


@pytest.mark.parametrize("refusals", [0, 3], ids=["deleted", "refused-at-first"])
async def test_wherever_the_delete_stops_all_of_the_source_goes_or_all_of_it_stays(
    monkeypatch: pytest.MonkeyPatch, refusals: int,
) -> None:
    lives = await _stop_before_every_step(monkeypatch, lambda w: setattr(w, "refusals", refusals), connector_type=SOURCE)

    ends = set()
    for name, world in lives:
        install(world, monkeypatch)
        left = Leftovers(world)
        assert _ended_well(world) is None, name
        await left.task()
        assert await left.owed() == [], name
        assert left.gone if world.gone() else left.whole, name
        ends.add(world.gone())
    assert ends == {True, False}


async def test_a_stop_between_the_record_and_the_first_row_is_finished_by_the_next_run(monkeypatch: pytest.MonkeyPatch) -> None:
    calm = install(World(connector_type=SOURCE), monkeypatch)
    await calm.delete()
    world = install(World(connector_type=SOURCE, die_before=calm.steps.index("graph: records deleted") + 1), monkeypatch)
    assert await world.ask()
    with pytest.raises(Killed):
        await world.live()
    await world.restart()
    left = Leftovers(world)
    assert len(world.records) == 3
    assert len(await left.owed()) == 1

    await left.task()
    assert len(await left.owed()) == 1

    await world.live()
    assert world.gone()
    await left.task()
    assert left.gone
    assert await left.owed() == []


@pytest.mark.parametrize("ends", ["later", "while-the-task-reads"])
async def test_a_status_written_over_the_mark_does_not_end_the_removal(world: World, ends: str) -> None:
    world.part_ways = 3  # every try of the first run
    await world.delete()
    assert world.app["status"] == "DELETING"
    assert world.note()["state"] == storage_release.DELETE_BEGUN
    world.app["status"] = "IDLE"
    left = Leftovers(world)

    if ends == "while-the-task-reads":
        read = world.graph.get_document

        async def then_it_ends(*args: object, **kwargs: object) -> dict[str, Any] | None:
            world.graph.get_document = read
            app = await read(*args, **kwargs)
            await world.live()
            return app

        world.graph.get_document = then_it_ends

    await left.task()
    assert left.whole
    assert len(await left.owed()) == 1

    await world.live()
    assert world.gone()
    await left.task()
    assert left.gone
    assert await left.owed() == []


async def test_a_source_that_was_put_back_stays_whole_and_owes_nothing(world: World) -> None:
    world.refusals = 3
    await world.delete()
    assert world.untouched()
    left = Leftovers(world)
    assert len(await left.owed()) == 1

    keys = world.settings.list_keys_in_directory

    async def unreadable(directory: str) -> list[str]:
        if directory.startswith(storage_release.PENDING_DIRECTORY):
            raise ConnectionError("settings store is away")
        return await keys(directory)

    world.settings.list_keys_in_directory = unreadable
    assert (await left.task()).failed == 1
    assert left.whole
    assert len(await left.owed()) == 1

    world.settings.list_keys_in_directory = keys
    await left.task()
    assert left.whole
    assert await left.owed() == []


async def test_nothing_is_removed_while_the_state_of_the_delete_cannot_be_read(world: World) -> None:
    await world.delete()
    assert world.gone()
    left, read = Leftovers(world), storage_release._STORE.read
    storage_release._STORE.read = AsyncMock(side_effect=ConnectionError("settings store is away"))
    try:
        assert (await left.task()).failed == 1
    finally:
        storage_release._STORE.read = read
    assert left.whole
    assert len(await left.owed()) == 1

    await left.task()
    assert left.gone


@pytest.mark.parametrize(("stored", "named", "skipped"), [
    ("Google Drive", "customsource", False), (SOURCE, "googledrive", True), (None, "customsource", True),
], ids=["the-stored-type-decides", "pushed-whatever-the-event-says", "nothing-read"])
async def test_a_sync_is_skipped_by_the_stored_type(world: World, stored: str | None, named: str, skipped: bool) -> None:
    service = EventService(MagicMock(), world.container, world.graph)
    doc = None if stored is None else {"id": CONNECTOR, "orgId": ORG, "type": stored, "isActive": False}
    service._connector_for_org = AsyncMock(return_value=(doc, True))
    service._drop_queued_intent = AsyncMock()

    await service._start_sync_with_lease(named, {"orgId": ORG, "connectorId": CONNECTOR}, MagicMock(), MagicMock())
    await runs_end()

    said = " ".join(str(c.args[0]) for c in [*service.logger.info.call_args_list, *service.logger.warning.call_args_list])
    assert ("content is pushed into it" in said) is skipped, said
    assert ("connector is disabled" in said) is not skipped, said
