"""A re-index of a Drive Workspace item that turned limited, beside a running sync, with no feed entry for the item: the
real connector, processor, checkpoints and access check on a real graph, against a simulated Drive. Its other writes are
refused; that the item inherits nothing is applied at once, and the next sync settles what is below it."""

import asyncio
import contextlib
import copy
import uuid
from collections.abc import AsyncIterator, Callable

import google_behaviour_fakes as fakes
import pytest

from app.config.constants.arangodb import AppStatus, CollectionNames
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    ReindexSuperseded,
    unless_synced_since,
)
from app.connectors.sources.google.drive.team import connector as drive_module
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.models.permission import EntityType, Permission, PermissionType

from .test_drive_reindex_beside_sync import _mark, _reader, _stored
from .test_foreign_drive_simulated_sync import (
    ALICE,
    BOB,
    CAROL,
    FOREIGN,
    OWN,
    Sim,
    _org,
    graph,  # noqa: F401
    store,  # noqa: F401
)

pytestmark = pytest.mark.integration

@pytest.fixture
async def sim(graph: Callable[[str], object], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Sim]:  # noqa: F811
    org, http = uuid.uuid4().hex[:24], fakes.FakeGoogleHttp()
    http.install(monkeypatch)
    async with _org(Sim(graph(org), org, http)) as s:
        yield s


async def _shared_drive(sim: Sim, drive: str, kind: str) -> None:
    """x is shared with Alice; Bob and Carol reach it through the drive. A folder holds a file, "in", on which Carol has
    a stored grant of her own too."""
    sim.world.add_drive(drive, "Drive", {BOB: "organizer", CAROL: "reader"})
    sim.world.drives[drive]["foreign"] = drive == FOREIGN
    if kind == "folder":
        sim.world.folder("x", "X", parent=drive, perms=[_reader(ALICE)])
        sim.world.add_item("in", "in.txt", parent="x", drive_id=drive)
    else:
        sim.world.add_item("x", "x.txt", parent=drive, drive_id=drive, perms=[_reader(ALICE)])
    for _ in range(2):
        await sim.sync()
    if kind == "folder":
        await sim.processor.add_permission_to_record(await sim.record("in"), [
            Permission(email=CAROL, external_id=CAROL, type=PermissionType.READ, entity_type=EntityType.USER)])
    assert not sim.incomplete and await sim.wrong() == []


def _unreported(sim: Sim, change: Callable[[], None]) -> None:
    before = len(sim.world.log)
    change()
    del sim.world.log[before:]


async def _reindex_beside_a_sync(sim: Sim, monkeypatch: pytest.MonkeyPatch, *items: str) -> bool:
    """The items re-indexed as Alice in one call, while a sync runs that has read them before. Whether a write was refused."""
    readers = drive_module.get_impersonation_candidates

    async def alice_first(*args: object) -> list:
        return sorted(await readers(*args), key=lambda user: user.email != ALICE)

    records = [await _stored(sim, item) for item in items]
    await _mark(sim, status=AppStatus.SYNCING.value)
    with monkeypatch.context() as patched:
        patched.setattr(drive_module, "get_impersonation_candidates", alice_first)
        async with unless_synced_since(sim.provider, sim.connector_id) as stamp:
            with contextlib.suppress(ReindexSuperseded):
                await sim.connector.reindex_records(records)
    await _mark(sim, status=AppStatus.IDLE.value)
    return stamp.tripped


def _the_list(sim: Sim, drive: str, listing: str) -> None:
    sim.world.drives[drive]["members"][BOB] = "reader"
    if listing == "fails":
        sim.http.fail("GET", "/drive/v3/files/x/permissions", 500, "backendError")


@pytest.mark.parametrize("listing", ["nobody can read", "fails"])
@pytest.mark.parametrize(("drive", "kind"), [(OWN, "folder"), (OWN, "file"), (FOREIGN, "folder")],
                         ids=["a folder", "a file", "a folder of another organization's drive"])
async def test_an_item_that_turned_limited_inherits_nothing_at_once(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, drive: str, kind: str, listing: str,
) -> None:
    await _shared_drive(sim, drive, kind)
    _unreported(sim, lambda: sim.world.limit("x"))
    _the_list(sim, drive, listing)
    assert await _reindex_beside_a_sync(sim, monkeypatch, "x") or listing == "fails", "its writes are refused"
    assert not await sim.opens(BOB, "x")
    # In another organization's drive each member also holds a grant of their own, which the next sync checks.
    assert drive == FOREIGN or not await sim.opens(CAROL, "x")
    sim.http.clear_faults()
    await sim.sync()
    await sim.sync()
    assert [w for w in await sim.wrong() if w.startswith("EXTRA")] == []


async def _refused_write(self: GoogleDriveTeamConnector, *_a: object, **_k: object) -> None:
    await self.drive_delta_sync_point.update_sync_point("earlier", {"write": 1}, unless_synced=True)


async def test_a_write_refused_before_its_access_is_read_changes_nothing_about_that(
    sim: Sim, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _shared_drive(sim, OWN, "file")
    _unreported(sim, lambda: sim.world.limit("x"))
    _the_list(sim, OWN, "nobody can read")

    with monkeypatch.context() as patched:
        patched.setattr(GoogleDriveTeamConnector, "_read_item_access", _refused_write)
        assert await _reindex_beside_a_sync(sim, monkeypatch, "x")
    assert not await sim.opens(CAROL, "x")


async def test_the_rest_of_a_refused_batch_is_still_read(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first file's owner is gone and Carol has lost it, so the first write is a removal that is refused."""
    sim.world.add_item("first", "first.txt", parent=sim.world.users[BOB].root_id, owner=BOB, perms=[_reader(ALICE), _reader(CAROL)])
    await _shared_drive(sim, OWN, "file")
    sim.world.users[BOB].suspended = True
    sim.world.files["first"].perm_access = "forbidden"
    _unreported(sim, lambda: (sim.world.unshare("first", CAROL), sim.world.limit("x")))
    _the_list(sim, OWN, "nobody can read")
    sim.connector._holders_checked.clear()  # whom the last sync asked does not count for a re-index
    assert await _reindex_beside_a_sync(sim, monkeypatch, "first", "x")
    assert not await sim.opens(CAROL, "x")


@pytest.mark.parametrize("kind", ["folder", "file"])
async def test_a_limited_my_drive_item_whose_list_fails_loses_what_a_folder_above_it_shares(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    world, anyone = sim.world, {"type": "anyone", "role": "reader", "allowFileDiscovery": True}
    world.folder("top", "Top", parent=world.users[ALICE].root_id, owner=ALICE, perms=[anyone])
    if kind == "folder":
        world.folder("x", "X", parent="top", owner=ALICE, perms=[dict(anyone)])
    else:
        world.add_item("x", "x.txt", parent="top", owner=ALICE, perms=[dict(anyone)])
    await sim.sync()
    assert await sim.opens(CAROL, "x")
    _unreported(sim, lambda: world.limit("x"))
    world.files["x"].perms[:] = [p for p in world.files["x"].perms if p["type"] != "anyone"]
    sim.http.fail("GET", "/drive/v3/files/x/permissions", 500, "backendError")
    await _reindex_beside_a_sync(sim, monkeypatch, "x")
    assert not await sim.opens(CAROL, "x") and await sim.opens(CAROL, "top")


async def test_a_limited_my_drive_item_keeps_a_share_of_its_own_when_only_a_write_was_refused(
    sim: Sim, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The folder above it is shared the same way, which says nothing against the item's own share. A My Drive item stores its
    whole list and never inherits (`item_inherits_parent`), so that share is all that opens it, before and after."""
    world, anyone = sim.world, {"type": "anyone", "role": "reader", "allowFileDiscovery": True}
    world.folder("top", "Top", parent=world.users[ALICE].root_id, owner=ALICE, perms=[anyone])
    world.add_item("x", "x.txt", parent="top", owner=ALICE, perms=[dict(anyone)])
    await sim.sync()
    record = await sim.record("x")

    async def inherits() -> bool:
        return await sim.processor.inheritance_when_unreadable(CollectionNames.RECORDS.value, record.id)

    assert await sim.opens(CAROL, "x") and not await inherits()
    _unreported(sim, lambda: world.limit("x"))
    with monkeypatch.context() as patched:
        patched.setattr(GoogleDriveTeamConnector, "_read_item_access", _refused_write)
        assert await _reindex_beside_a_sync(sim, monkeypatch, "x")
    assert await sim.opens(CAROL, "x") and not await inherits()


async def test_a_folder_opened_again_and_then_limited_for_good_cuts_members_out(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """The re-index read the folder as limited; it was opened again before any sync met that, and is limited later."""
    await _shared_drive(sim, FOREIGN, "folder")
    _unreported(sim, lambda: sim.world.limit("x"))
    _the_list(sim, FOREIGN, "nobody can read")
    assert await _reindex_beside_a_sync(sim, monkeypatch, "x")
    _unreported(sim, lambda: sim.world.limit("x", limited=False))
    sim.world.rename("in", "renamed.txt")
    await sim.sync()
    sim.world.rename("in", "again.txt")
    await sim.sync()
    assert await sim.opens(CAROL, "in")
    sim.world.limit("x")
    await sim.sync()
    await sim.sync()
    assert [w for w in await sim.wrong() if w.startswith("EXTRA")] == []


async def test_a_folder_listed_while_a_sync_settles_the_list_stays_on_it(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """The re-index runs in another process, so no lock is shared. A folder that is settled leaves the list."""
    await _shared_drive(sim, OWN, "folder")
    other = copy.copy(sim.connector)
    other._limited_pending_lock, other.drive_delta_sync_point = asyncio.Lock(), copy.copy(sim.connector.drive_delta_sync_point)
    await sim.connector._queue_limited_subtree(OWN, "settled")
    await sim.connector._queue_limited_subtree(OWN, "again")

    async def settles(_self: object, _drive: str, folder: str, *_a: object) -> bool:
        if folder == "settled":
            await other._queue_limited_subtree(OWN, "x")
        return True

    with monkeypatch.context() as patched:
        patched.setattr(GoogleDriveTeamConnector, "_clear_cut_out_grants_below", settles)
        await sim.connector._clear_cut_out_grants_below_limited_folders()
    assert set(await sim.connector._load_limited_pending()) == {(OWN, "x")}
