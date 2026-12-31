"""A re-index of a Drive Workspace file whose sharing nobody can read, with a whole sync between its answers from Google
and its writes: the real connector, processor, checkpoints and access check on a real graph, against a simulated Drive.
What the sync stored is newer, so it stands, and no later run takes any of it away for what the re-index had read. What
that sync did not meet is asked about again by the next one."""

import asyncio
import contextlib
import contextvars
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
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.sources.google.drive.team import connector as drive_module
from app.connectors.sources.google.drive.team.connector import (
    GoogleDriveTeamConnector,
    _reindex_notes,
)
from app.ee.permission_sync import google_drive_workspace
from app.ee.permission_sync.google_drive_workspace import (
    HOLDER_RECHECK_SYNC_POINT_KEY,
)
from app.models.entities import Record
from app.utils.time_conversion import get_epoch_timestamp_in_ms

from .test_foreign_drive_simulated_sync import (
    ALICE,
    BOB,
    CAROL,
    OWN,
    Sim,
    _org,
    graph,  # noqa: F401
    store,  # noqa: F401
)

pytestmark = pytest.mark.integration

TEAM = "team@example.com"
GUEST = "guest@partner.example"  # signs in to PipesHub; Google cannot be asked as them


def _reader(email: str) -> dict:
    return {"type": "user", "role": "reader", "emailAddress": email}


@pytest.fixture
async def sim(graph: Callable[[str], object], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Sim]:  # noqa: F811
    """f was Bob's, shared with Alice and Carol, and is now in a shared drive where only Bob reads and nobody can list
    who has access. No sync has met the move."""
    org, http = uuid.uuid4().hex[:24], fakes.FakeGoogleHttp()
    http.install(monkeypatch)
    async with _org(Sim(graph(org), org, http, guests=(GUEST,))) as s:
        s.world.add_drive(OWN, "Own", {BOB: "reader"})
        s.world.add_item("f", "f.txt", parent=s.world.users[BOB].root_id, owner=BOB, perms=[_reader(ALICE), _reader(CAROL)])
        await s.sync()
        assert await _who(s) == {ALICE, BOB, CAROL}
        s.world.files["f"].meta.pop("owners", None)
        s.world.move_to("f", OWN)
        yield s


async def _who(sim: Sim) -> set[str]:
    return {p for p in (*sim.people, *sim.guests) if await sim.opens(p, "f")}


async def _stored(sim: Sim, item: str = "f") -> Record:
    """The item's record with its type, as the event service hands it to a re-index."""
    stored = await sim.provider.get_records_by_status(sim.org, sim.connector_id, None, limit=100)
    return next(r for r in stored if r.external_record_id == item)


async def _owed(sim: Sim) -> list[str]:
    return (await sim.connector.drive_delta_sync_point.read_sync_point(HOLDER_RECHECK_SYNC_POINT_KEY)).get("items") or []


async def _mark(sim: Sim, **fields: object) -> None:
    """The app as the service marks it when a sync starts and ends."""
    assert await sim.provider.update_node(sim.connector_id, CollectionNames.APPS.value, fields)


async def _marked_sync(sim: Sim) -> None:
    await _mark(sim, **{ConnectorStateKeys.LAST_SYNC_STARTED_AT: 2_000})
    await sim.sync()
    await _mark(sim, **{ConnectorStateKeys.LAST_SYNC_FINISHED_AT: 3_000})


async def _sync_that_reads_the_list(sim: Sim, *shares: dict) -> None:
    """A whole sync, while Bob manages the drive; he does not afterwards."""
    for share in shares:
        sim.world.share("f", share)
    sim.world.drives[OWN]["members"][BOB] = "organizer"
    await _marked_sync(sim)
    sim.world.drives[OWN]["members"][BOB] = "reader"
    assert not sim.incomplete


async def _reindex(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, *, no_answer_for: str | None = None, meanwhile: tuple[dict, ...] | None = None,
) -> bool:
    """Re-index f as the event service does, reading it as Bob: whom it reads as is never asked about. Once Google has said
    whether Alice and Carol open it, ``meanwhile`` a sync runs that finds these shares; Google has no answer about
    ``no_answer_for``. Returns whether a write was refused."""
    outside, answered, asked = contextvars.copy_context(), asyncio.Event(), set()
    real, readers = GoogleDriveTeamConnector._file_state_for, drive_module.get_impersonation_candidates

    async def bob_first(*args: object) -> list:
        return sorted(await readers(*args), key=lambda user: user.email != BOB)

    async def state(self: GoogleDriveTeamConnector, record: object, user: object, sources: dict) -> str:
        if _reindex_notes.get() is None:
            return await real(self, record, user, sources)  # asked by the sync
        found = None if user.email == no_answer_for else await real(self, record, user, sources)
        asked.add(user.email)
        if asked >= {ALICE, CAROL}:
            if meanwhile is not None:
                await asyncio.create_task(_sync_that_reads_the_list(sim, *meanwhile), context=outside)
            answered.set()
        await answered.wait()
        if found is None:
            raise ConnectionError("no answer")
        return found

    record = await _stored(sim)
    with monkeypatch.context() as patched:
        patched.setattr(GoogleDriveTeamConnector, "_file_state_for", state)
        patched.setattr(drive_module, "get_impersonation_candidates", bob_first)
        async with unless_synced_since(sim.provider, sim.connector_id) as stamp:
            with contextlib.suppress(ReindexSuperseded):
                await sim.connector.reindex_records([record])
    assert asked == {ALICE, CAROL}
    return stamp.tripped


async def test_people_a_sync_granted_since_keep_the_file(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    sim.world.files["f"].perms[:] = [_reader(ALICE)]
    assert await _reindex(sim, monkeypatch, meanwhile=(_reader(GUEST),))
    assert await _who(sim) == {ALICE, BOB, GUEST} and not await _owed(sim)
    await sim.sync()
    assert await _who(sim) == {ALICE, BOB, GUEST} and not await _owed(sim)


async def test_someone_who_could_not_open_it_and_was_granted_it_since_keeps_it(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """Google says Carol cannot open it and does not answer about Alice; then Carol and a guest are given it."""
    sim.world.files["f"].perms[:] = [_reader(ALICE)]
    assert await _reindex(sim, monkeypatch, no_answer_for=ALICE, meanwhile=(_reader(CAROL), _reader(GUEST)))
    assert await _who(sim) == {ALICE, BOB, CAROL, GUEST} and not await _owed(sim)
    await sim.sync()
    assert await _who(sim) == {ALICE, BOB, CAROL, GUEST} and not await _owed(sim)


async def test_an_answer_missing_before_a_sync_read_the_list_is_no_check_of_a_move(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both could open it, one answer is missing: the only write left to the re-index is that the check is owed."""
    assert await _reindex(sim, monkeypatch, no_answer_for=ALICE, meanwhile=(_reader(GUEST),))
    assert await _who(sim) == {ALICE, BOB, CAROL, GUEST} and not await _owed(sim)
    await sim.sync()
    assert await _who(sim) == {ALICE, BOB, CAROL, GUEST} and not await _owed(sim)


async def test_without_a_sync_only_whom_google_confirms_keeps_it(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    sim.world.files["f"].perms[:] = [_reader(ALICE)]
    assert not await _reindex(sim, monkeypatch)
    assert await _who(sim) == {ALICE, BOB} and not await _owed(sim)


async def test_without_a_sync_a_missing_answer_is_owed_and_asked_again(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    sim.world.files["f"].perms[:] = []
    assert not await _reindex(sim, monkeypatch, no_answer_for=ALICE)
    assert await _who(sim) == {ALICE, BOB}, "Carol goes at once; Alice's answer is missing"
    assert len(await _owed(sim)) == 1
    await sim.sync()
    assert await _who(sim) == {BOB} and not await _owed(sim)


@pytest.mark.parametrize("beside", [
    "no sync", "a sync that does not meet it", "a sync running at the start", "new users linked a moment ago"])
async def test_who_cannot_open_it_any_more_loses_it_though_no_feed_reports_it(
    graph: Callable[[str], object], monkeypatch: pytest.MonkeyPatch, beside: str,  # noqa: F811
) -> None:
    """f's owner has left, so nobody can list who has access. Carol lost it, and no feed says so: the re-index finds out."""
    org, http = uuid.uuid4().hex[:24], fakes.FakeGoogleHttp()
    http.install(monkeypatch)
    async with _org(Sim(graph(org), org, http, guests=(GUEST,))) as sim:
        world = sim.world
        world.add_item("f", "f.txt", parent=world.users[BOB].root_id, owner=BOB,
                       perms=[_reader(ALICE), _reader(CAROL), _reader(GUEST)])
        world.add_item("g", "g.txt", parent=world.users[ALICE].root_id, owner=ALICE)
        await sim.sync()
        world.users[BOB].suspended = True
        world.files["f"].perm_access = "forbidden"
        await sim.sync()
        assert await _who(sim) - {BOB} == {ALICE, CAROL, GUEST} and not await _owed(sim)
        world.files["f"].perms[:] = [p for p in world.files["f"].perms if p.get("emailAddress") != CAROL]

        outside, met, real = contextvars.copy_context(), [], GoogleDriveTeamConnector._file_state_for
        readers = drive_module.get_impersonation_candidates

        async def alice_first(*args: object) -> list:
            """A re-index reads the file as the first person the store names, and only PostgreSQL names them in an order."""
            return sorted(await readers(*args), key=lambda user: user.email != ALICE)

        async def state(self: GoogleDriveTeamConnector, record: object, user: object, sources: dict) -> str:
            found = await real(self, record, user, sources)
            met.append((user.email, found))
            if beside == "a sync that does not meet it" and len(met) == 1:
                world.rename("g", "h.txt")
                await asyncio.create_task(_marked_sync(sim), context=outside)
            return found

        if beside == "a sync running at the start":
            await _mark(sim, status=AppStatus.SYNCING.value)
        elif beside == "new users linked a moment ago":
            await _mark(sim, **{ConnectorStateKeys.USER_LINK_STARTED_AT: get_epoch_timestamp_in_ms()})
        sim.connector._holders_checked.clear()  # whom the last sync asked does not count for a re-index
        record = await _stored(sim)
        with monkeypatch.context() as patched:
            patched.setattr(GoogleDriveTeamConnector, "_file_state_for", state)
            patched.setattr(drive_module, "get_impersonation_candidates", alice_first)
            async with unless_synced_since(sim.provider, sim.connector_id) as stamp:
                with contextlib.suppress(ReindexSuperseded):
                    await sim.connector.reindex_records([record])
        await _mark(sim, status=AppStatus.IDLE.value)
        assert (CAROL, "not_found") in met and stamp.tripped == (beside != "no sync")
        await sim.sync()
        await sim.sync()
        assert await _who(sim) - {BOB} == {ALICE, GUEST} and not await _owed(sim)


@pytest.fixture
async def shared(graph: Callable[[str], object], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Sim]:  # noqa: F811
    """f is Bob's and nothing else is stored yet; Alice and Carol are in a group."""
    org, http = uuid.uuid4().hex[:24], fakes.FakeGoogleHttp()
    http.install(monkeypatch)
    async with _org(Sim(graph(org), org, http, guests=(GUEST,))) as s:
        s.world.add_group(TEAM, [ALICE, CAROL])
        s.world.add_item("f", "f.txt", parent=s.world.users[BOB].root_id, owner=BOB)
        yield s


async def _refused_reindex(sim: Sim) -> None:
    """A re-index of f that a running sync refuses."""
    await _mark(sim, status=AppStatus.SYNCING.value)
    sim.connector._holders_checked.clear()  # whom the last sync asked does not count for a re-index
    record = await _stored(sim)
    async with unless_synced_since(sim.provider, sim.connector_id) as stamp:
        with contextlib.suppress(ReindexSuperseded):
            await sim.connector.reindex_records([record])
    assert stamp.tripped
    await _mark(sim, status=AppStatus.IDLE.value)


@pytest.mark.parametrize("owed", [False, True], ids=["as left by the re-index", "control: a check is owed"])
@pytest.mark.parametrize("share", ["a group", "anyone"])
async def test_a_share_of_many_outlasts_one_person_who_cannot_open_it(
    shared: Sim, monkeypatch: pytest.MonkeyPatch, share: str, owed: bool,
) -> None:
    """f's list can be read. A re-index that would write a new name is refused; in the next sync, after it has listed the
    groups, Google answers "not found" for Carol alone, who cannot open it for a reason of her own."""
    sim, world = shared, shared.world
    world.files["f"].perms.append(
        {"type": "group", "role": "reader", "emailAddress": TEAM} if share == "a group"
        else {"type": "anyone", "role": "reader", "allowFileDiscovery": True})
    await sim.sync()
    assert await _who(sim) == {ALICE, BOB, CAROL}
    world.files["f"].perms.append(_reader(GUEST))
    await _refused_reindex(sim)

    recheck = GoogleDriveTeamConnector._recheck_parked_holders

    async def carol_goes_first(self: GoogleDriveTeamConnector) -> None:
        sim.http.fail("GET", "/drive/v3/files/f", 404, "notFound", when=lambda r: r.identity == CAROL)
        if owed:
            await self._change_owed_checks(owed={"f:"})
        await recheck(self)

    with monkeypatch.context() as patched:
        patched.setattr(GoogleDriveTeamConnector, "_recheck_parked_holders", carol_goes_first)
        await sim.sync()
    if owed:  # the question this share must not be put to: its one "not found" is taken for everyone
        assert ALICE not in await _who(sim)
        return
    assert {ALICE, BOB} <= await _who(sim), "the others keep what the share gives them"
    sim.http.clear_faults()
    await sim.sync()
    assert {ALICE, BOB} <= await _who(sim) and not await _owed(sim)


async def _no_answer(*_: object, **__: object) -> None:
    raise ConnectionError("no answer")


@pytest.mark.parametrize("undecided", ["another answer is missing", "a group cannot be read", "the write fails"])
async def test_who_cannot_open_a_moved_file_goes_where_the_sync_cannot_settle_it(
    shared: Sim, monkeypatch: pytest.MonkeyPatch, undecided: str,
) -> None:
    """Carol has the file from a group, or a share of her own where the group's people are not known."""
    sim, world = shared, shared.world
    own = undecided == "a group cannot be read"
    if own:
        world.add_group(TEAM, [ALICE])
    world.add_drive(OWN, "Own", {BOB: "reader"})
    world.files["f"].perms += [{"type": "group", "role": "reader", "emailAddress": TEAM}, *([_reader(CAROL)] if own else [])]
    await sim.sync()
    assert await _who(sim) == {ALICE, BOB, CAROL}
    world.files["f"].perms[:] = []
    world.files["f"].meta.pop("owners", None)
    world.move_to("f", OWN)
    with monkeypatch.context() as patched:
        if undecided == "another answer is missing":
            sim.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == ALICE)
        elif own:
            patched.setattr(GoogleDriveTeamConnector, "_synced_group_members", _no_answer)
        else:
            patched.setattr(type(sim.processor), "replace_record_grants", _no_answer)
        await sim.sync()
        assert CAROL not in await _who(sim) and await _owed(sim)
    sim.http.clear_faults()
    await sim.sync()
    assert await _who(sim) == {BOB} and not await _owed(sim)


@pytest.mark.parametrize("undecided", ["her answer is missing", "the write fails"])
async def test_who_still_opens_a_moved_file_after_its_group_went_gets_it_once_google_answers(
    shared: Sim, monkeypatch: pytest.MonkeyPatch, undecided: str,
) -> None:
    """Alice had the file from the group alone and still opens it where it is now. The group goes at once, for Carol does not
    open it; nothing in Alice's own feed reports the file, so only the check that is owed can bring it back to her. Where
    only the write of what was settled fails, her answer is there, and she keeps the file."""
    sim, world = shared, shared.world
    world.add_drive(OWN, "Own", {BOB: "reader"})
    world.files["f"].perms.append({"type": "group", "role": "reader", "emailAddress": TEAM})
    await sim.sync()
    assert await _who(sim) == {ALICE, BOB, CAROL}
    before = len(world.log)
    world.files["f"].perms[:] = [_reader(ALICE)]
    world.files["f"].meta.pop("owners", None)
    world.move_to("f", OWN)
    for change in world.log[before:]:
        change.affected.discard(ALICE)
    with monkeypatch.context() as patched:
        if undecided == "her answer is missing":
            sim.http.fail("GET", "/drive/v3/files/f", 500, "backendError", when=lambda r: r.identity == ALICE)
        else:
            patched.setattr(type(sim.processor), "replace_record_grants", _no_answer)
        for _ in range(2):
            await sim.sync()
            assert await _who(sim) == ({BOB} if undecided == "her answer is missing" else {ALICE, BOB}) and await _owed(sim)
    sim.http.clear_faults()
    await sim.sync()
    assert await _who(sim) == {ALICE, BOB} and not await _owed(sim)


@pytest.mark.parametrize("beside", ["nothing", "a re-index before", "a full sync between"])
async def test_a_group_that_changed_is_followed_on_a_restricted_drive_nobody_lists(
    graph: Callable[[str], object], monkeypatch: pytest.MonkeyPatch, beside: str,  # noqa: F811
) -> None:
    """The group is stored as its people, as one of them is outside the domain. Carol leaves it, and one question a run is
    asked."""
    org, http = uuid.uuid4().hex[:24], fakes.FakeGoogleHttp()
    http.install(monkeypatch)
    async with _org(Sim(graph(org), org, http, guests=(GUEST,))) as sim:
        sim.world.add_group(TEAM, [ALICE, CAROL, GUEST])
        sim.world.add_drive(OWN, "Own", {BOB: "organizer"}, restrictions={"domainUsersOnly": True})
        for item in ("f", "g"):
            sim.world.add_item(item, f"{item}.txt", parent=OWN, drive_id=OWN, perms=[
                {"type": "group", "role": "reader", "emailAddress": TEAM}])
        await sim.sync()
        del sim.world.drives[OWN]["members"][BOB]
        await sim.sync()
        for item in ("f", "g"):
            assert [await sim.opens(who, item) for who in (ALICE, CAROL, GUEST)] == [True, True, False]
        monkeypatch.setattr(google_drive_workspace, "HOLDER_QUESTIONS_A_RUN", 1)
        sim.world.groups[TEAM]["members"].remove(CAROL)
        if beside == "a re-index before":
            async with unless_synced_since(sim.provider, sim.connector_id):
                await sim.connector.reindex_records([await _stored(sim)])
        await sim.sync()
        assert [await sim.opens(CAROL, item) for item in ("f", "g")].count(True) <= 1
        await (sim.full_resync() if beside == "a full sync between" else sim.sync())
        for item in ("f", "g"):
            assert [await sim.opens(who, item) for who in (ALICE, CAROL)] == [True, False]


async def test_a_full_sync_asks_who_still_opens_a_file_of_a_drive_whose_sharing_nobody_reads(
    graph: Callable[[str], object], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Alice's share stays and Carol's goes, once the drive has readers only. No feed reports it."""
    org, http = uuid.uuid4().hex[:24], fakes.FakeGoogleHttp()
    http.install(monkeypatch)
    async with _org(Sim(graph(org), org, http)) as sim:
        sim.world.add_drive(OWN, "Own", {BOB: "organizer"})
        sim.world.add_item("f", "f.txt", parent=OWN, drive_id=OWN, perms=[_reader(ALICE), _reader(CAROL)])
        await sim.sync()
        sim.world.drives[OWN]["members"][BOB] = "reader"
        await sim.sync()
        assert await _who(sim) == {ALICE, BOB, CAROL}
        sim.world.files["f"].perms[:] = [_reader(ALICE)]
        await sim.full_resync()
        assert await _who(sim) == {ALICE, BOB}


async def test_a_group_that_lost_a_file_nobody_can_list_loses_it(shared: Sim) -> None:
    sim, world = shared, shared.world
    world.files["f"].perms.append({"type": "group", "role": "reader", "emailAddress": TEAM})
    await sim.sync()
    world.users[BOB].suspended = True
    world.files["f"].perm_access = "forbidden"
    await sim.sync()
    assert await _who(sim) - {BOB} == {ALICE, CAROL}
    # Alice keeps a share of her own, so there is still someone who can read the file for the re-index.
    world.files["f"].perms[:] = [_reader(ALICE)]
    await _refused_reindex(sim)
    assert [entry.rpartition(":")[0] for entry in await _owed(sim)] == ["f:"]
    await sim.sync()
    await sim.sync()
    assert CAROL not in await _who(sim) and not await _owed(sim)


@pytest.mark.parametrize("stored", ["no list yet", "a list"])
@pytest.mark.parametrize("reindex", ["whose write was refused", "that no sync has met"])
@pytest.mark.parametrize("first", ["the re-index", "the sync"])
async def test_two_processes_that_change_the_owed_checks_lose_neither(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, first: str, stored: str, reindex: str,
) -> None:
    """One writes the list between the other's read and its write. Each has a connector of its own, so no lock is shared."""
    mine, other = sim.connector, copy.copy(sim.connector)
    other._holder_recheck_lock, other.drive_delta_sync_point = asyncio.Lock(), copy.copy(mine.drive_delta_sync_point)
    if stored == "a list":
        await mine._park_holder_recheck("before", None)

    async def by_reindex(connector: GoogleDriveTeamConnector) -> None:
        if reindex == "whose write was refused":
            await connector._change_owed_checks(owed={"f:"}, unless_synced=False)
            return
        async with unless_synced_since(sim.provider, sim.connector_id) as stamp:  # locks the app too, before the list
            await connector._park_holder_recheck("f", None)
        assert not stamp.tripped

    async def by_sync(connector: GoogleDriveTeamConnector) -> None:
        await connector._park_holder_recheck("g", None, changed_drive=True)

    start, between = (by_reindex, by_sync) if first == "the re-index" else (by_sync, by_reindex)
    read, write = sim.provider.get_sync_point, sim.provider.upsert_sync_point
    outside, second, writes = contextvars.copy_context(), [], asyncio.Event()

    async def writing(key: str, *args: object, **kwargs: object) -> bool:
        if second and asyncio.current_task() is second[0]:
            writes.set()
        return await write(key, *args, **kwargs)

    async def overtaken(key: str, *args: object, **kwargs: object) -> dict | None:
        found = await read(key, *args, **kwargs)
        if not second and key.endswith(HOLDER_RECHECK_SYNC_POINT_KEY):
            second.append(asyncio.create_task(between(other), context=outside))
            await asyncio.wait_for(writes.wait(), 30)
            await asyncio.wait(second, timeout=2)  # done, or waiting for the first one's transaction
        return found

    with monkeypatch.context() as patched:
        patched.setattr(sim.provider, "get_sync_point", overtaken)
        patched.setattr(sim.provider, "upsert_sync_point", writing)
        await asyncio.wait_for(start(mine), 60)
        await asyncio.wait_for(second[0], 60)
    assert await _owed(sim) == [*(["before:"] if stored == "a list" else []), "f:", "g::moved"]
