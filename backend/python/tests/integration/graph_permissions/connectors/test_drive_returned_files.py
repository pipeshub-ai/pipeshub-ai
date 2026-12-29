"""A file the Drive sync put in the trash comes back when Drive has it again: a drive left out by the sync filter and
let back in, a file put in Google's trash and taken out. With the access Drive gives now, not what it had before.
On Neo4j and ArangoDB here, on PostgreSQL in ``graph_db/postgres/test_drive_returned_files_pg.py``."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[3] / "unit" / "connectors" / "sources" / "google" / "behaviour"))
import asyncio
import contextlib
import copy
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable

import google_behaviour_fakes as fakes
import googleapiclient.http
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from drive_world import FOLDER, GDOC, DriveWorld

from app.config.constants.arangodb import CollectionNames, Connectors, DeleteSource
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.sync.sync_runner import _unlink_what_full_sync_missed
from app.connectors.sources.google.drive.individual import (
    connector as individual_connector,
)
from app.connectors.sources.google.drive.individual.connector import (
    GoogleDriveIndividualConnector,
)
from app.connectors.sources.google.drive.team import connector as team_connector
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.connectors.sources.google.drive.utils.drive_full_sync_reconciler import (
    DriveSyncIncomplete,
)
from app.core.org_context import OrgContext, bind
from app.models.entities import RecordType
from app.services.graph_db.common.record_visibility import in_connector_trash

from ...graph_db.postgres.pg_support import OrgBound
from ..processor_harness import build_processor
from ..write_path_support import TS

pytestmark = pytest.mark.integration

ADMIN, ALICE, BOB, CAROL = (f"{n}@example.com" for n in ("admin", "alice", "bob", "carol"))
PEOPLE = (ALICE, BOB, CAROL)
OWN = "0AOWN"


class DirectoryWorld(DriveWorld):
    """The simulator, with the mark Google puts on a deleted account that a share still names (Permission.deleted)."""

    marked: frozenset[str] = frozenset()

    def _permissions_list(self, req: object) -> object:
        answer = super()._permissions_list(req)
        for entry in answer.get("permissions", []) if isinstance(answer, dict) else ():
            if entry.get("emailAddress") in self.marked:
                entry["deleted"] = True
        return answer


class Sim:
    """One organization: its Google account (``admin``, ``people`` and ``domain``) and its PipesHub org, which also
    holds ``guests``, people of other accounts who sign in to it. With ``monkeypatch`` it puts its own Google in
    place before each run, so two of them can share a graph."""

    def __init__(
        self, provider: object, org: str, http: object, *, admin: str = ADMIN, people: tuple[str, ...] = PEOPLE,
        domain: str = "example.com", guests: tuple[str, ...] = (), monkeypatch: pytest.MonkeyPatch | None = None,
    ) -> None:
        self.provider, self.org, self.http = provider, org, http
        self.admin, self.people, self.guests, self.monkeypatch = admin, people, guests, monkeypatch
        self.connector_id = f"conn-{uuid.uuid4().hex[:8]}"
        self.world = DirectoryWorld(http, domain=domain)
        self.world.admin_email = admin
        self.world.hide_unreadable_parents = True
        for email in (admin, *people):
            self.world.add_user(email)
        self.processor, _ = build_processor(provider, org)
        self.connector: GoogleDriveTeamConnector | None = None
        self.user_ids = {e: f"u{i}{uuid.uuid4().hex[:8]}" for i, e in enumerate((*people, *guests))}
        self.incomplete = False
        self.config: dict = {}

    async def seed(self) -> None:
        await self.provider.batch_upsert_nodes(
            [{"_key": self.org, "accountType": "enterprise", "isActive": True, "name": "Test Org",
              "createdAtTimestamp": TS, "updatedAtTimestamp": TS}], collection=CollectionNames.ORGS.value)
        await self.provider.batch_upsert_nodes(
            [{"_key": self.connector_id, "orgId": self.org, "name": "Drive Workspace", "type": Connectors.GOOGLE_DRIVE_WORKSPACE.value,
              "appGroup": "Google Workspace", "scope": "team", "isActive": True, "createdAtTimestamp": TS}],
            collection=CollectionNames.APPS.value)
        await self.provider.batch_upsert_nodes(
            [{"_key": key, "userId": key, "email": email, "fullName": email, "orgId": self.org, "isActive": True,
              "createdAtTimestamp": TS, "updatedAtTimestamp": TS} for email, key in self.user_ids.items()],
            collection=CollectionNames.USERS.value,
        )
        # The org's active users, as sign-up links them: only theirs are synced.
        await self.provider.batch_create_edges(
            [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": self.org,
              "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
              "createdAtTimestamp": TS, "updatedAtTimestamp": TS} for key in self.user_ids.values()],
            collection=CollectionNames.BELONGS_TO.value,
        )

    async def sync(self) -> None:
        if self.monkeypatch is not None:
            self.http.install(self.monkeypatch)
        with self.bound():
            await self._sync()

    async def _connect(self) -> None:
        if self.connector is None:
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
            account = {"type": "service_account", "project_id": "sim", "private_key_id": "k", "private_key": key,
                       "client_email": "sync@sim.iam.gserviceaccount.com", "client_id": "1", "token_uri": fakes.TOKEN_URI}
            self.config["auth"] = {"serviceAccountJson": json.dumps(account), "adminEmail": self.admin}
            config = fakes.FakeConfigService(self.connector_id, self.config)
            self.connector = GoogleDriveTeamConnector(
                logging.getLogger("drive-sim"), self.processor, self.processor.data_store_provider, config,
                self.connector_id, "team", "admin-user")
            assert await self.connector.init()

    async def restart(self) -> None:
        """Another process takes the connector over: a new object that has not synced."""
        await self.close()
        self.connector = None

    async def reindex(self, file_id: str) -> None:
        if self.monkeypatch is not None:
            self.http.install(self.monkeypatch)
        record = await self.record(file_id)
        with self.bound():
            await self._connect()
            await self.connector.reindex_records([record])

    async def _sync(self) -> None:
        await self._connect()
        try:
            await self.connector.run_sync()
            self.incomplete = False
        except DriveSyncIncomplete:
            self.incomplete = True

    def bound(self) -> contextlib.AbstractContextManager:
        """This org as the ambient one, as its sync job and its users' requests run."""
        return bind(OrgContext(self.org, None, "job", "job:test", "t"))

    async def close(self) -> None:
        if self.connector is not None:
            with self.bound():
                await self.connector.cleanup()

    async def full_resync(self, *, unlink: bool = True) -> None:
        """A full sync as the sync runner does it: every sync point of the connector goes first, and what the run
        did not write loses its links after it (not when the run skipped part of the source: ``unlink``)."""
        with self.bound():
            _, deleted = await self.provider.delete_sync_points_by_connector_id(connector_id=self.connector_id)
            assert deleted
            seen = self.processor.begin_full_sync_run(self.connector_id)
            try:
                await self.sync()
                if unlink:
                    await _unlink_what_full_sync_missed(
                        self.connector, self.connector_id, self.provider, logging.getLogger("drive-sim"), seen)
            finally:
                self.processor.end_full_sync_run(self.connector_id, seen)

    async def record(self, file_id: str) -> object:
        with self.bound():
            return await self.processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=file_id)

    async def opens(self, email: str, file_id: str) -> bool:
        record = await self.record(file_id)
        with self.bound():
            return record is not None and bool(
                await self.provider.check_record_access_with_details(self.user_ids[email], self.org, record.id))

    async def wrong(self, files: list[str] | None = None, *, people: tuple[str, ...] | None = None) -> list[str]:
        """Every user and file where PipesHub and Google disagree."""
        out = []
        roots = {u.root_id for u in self.world.users.values()} | set(self.world.drives)
        for file_id in files or [f for f in self.world.files if f not in roots]:
            for email in people or self.people:
                google, here = self.world.can_open(file_id, email), await self.opens(email, file_id)
                if google != here:
                    out.append(f"{'EXTRA' if here else 'LOST'} {email.split('@')[0]} {file_id}")
        return sorted(out)


@pytest.fixture(params=["arango", "neo4j"])
def store(request: pytest.FixtureRequest) -> object | None:
    """The provider of the case's own store, so a case needs no other one running; the PostgreSQL file answers None."""
    return request.getfixturevalue(f"{request.param}_provider")


@pytest.fixture
async def graph(store: object | None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[[str], object]]:
    """The graph each org's sync writes to, by org: one store, as on one deployment."""
    if not os.environ.get("SECRET_KEY"):
        monkeypatch.setenv("SECRET_KEY", "simulated")
    real_sleep = asyncio.sleep

    async def no_wait(_delay: float, *_a: object, **_k: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    monkeypatch.setattr(googleapiclient.http, "time", type("T", (), {"sleep": staticmethod(lambda _s: None)}))
    if store is None:
        from app.core.db import DbConfig, KernelDB
        from app.services.graph_db.postgres.provider import PostgresGraphProvider
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        try:
            pg = PostgresGraphProvider(logging.getLogger("pg-graph"), db)
            yield lambda org: OrgBound(pg, org)
        finally:
            await db.close()
    else:
        yield lambda _org: store


@contextlib.asynccontextmanager
async def _org(sim: Sim, *, hold: bool = True) -> AsyncIterator[Sim]:
    """The org seeded; with ``hold`` its context stays bound for the test, which a second org cannot nest in."""
    try:
        with sim.bound():
            await sim.seed()
        with sim.bound() if hold else contextlib.nullcontext():
            yield sim
    finally:
        await sim.close()


@pytest.fixture
async def sim(graph: Callable[[str], object], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Sim]:
    org = uuid.uuid4().hex[:24]
    http = fakes.FakeGoogleHttp()
    http.install(monkeypatch)
    async with _org(Sim(graph(org), org, http)) as world:
        yield world


def own(sim: Sim, members: dict[str, str], files: int = 2) -> None:
    sim.world.add_drive(OWN, "Team drive", {ADMIN: "organizer", **members})
    for i in range(files):
        sim.world.add_item(f"f{i}", f"f{i}.txt", parent=OWN)


MANAGERS = pytest.mark.parametrize("managers", ["managers stay", "nobody manages it"])


def _nobody_manages(sim: Sim) -> None:
    sim.world.drives[OWN]["members"].update({ADMIN: "reader", BOB: "reader"})


async def run(sim: Sim, then: str) -> None:
    await (sim.sync() if then == "sync" else sim.full_resync())


@MANAGERS
@pytest.mark.parametrize("through", ["person", "group", "domain", "anyone", "membership"])
@pytest.mark.parametrize(("left", "then"), [
    ("filter", "full_resync"),  # a filter change asks for one
    ("google_trash", "sync"), ("google_trash", "full_resync"),
])
async def test_a_file_that_returns_is_open_to_whom_drive_opens_it(
    sim: Sim, left: str, then: str, through: str, managers: str,
) -> None:
    """What opened the file to Carol is taken back while the file is away: a share with her, with a group she is in,
    with her domain or with anyone, or her place in the shared drive. The admin and Bob manage the drive and may read
    who a file is shared with; with both made readers meanwhile nobody may, and the trash kept the grants from before."""
    own(sim, {ALICE: "reader", BOB: "organizer"})
    share = {
        "person": {"type": "user", "emailAddress": CAROL}, "group": {"type": "group", "emailAddress": "team@example.com"},
        "domain": {"type": "domain", "domain": "example.com", "allowFileDiscovery": True},
        "anyone": {"type": "anyone", "allowFileDiscovery": True},
    }.get(through)
    sim.world.add_group("team@example.com", [CAROL])
    if share:
        sim.world.share("f0", {**share, "role": "reader"})
    else:
        sim.world.drives[OWN]["members"][CAROL] = "reader"
    await sim.sync()
    assert await sim.wrong() == [] and await sim.opens(CAROL, "f0")
    before = (await sim.record("f0")).id
    if left == "filter":
        sim.config["filters"] = {"sync": {"values": {"drive_ids": {"operator": "not_in", "type": "list", "value": [OWN]}}}}
    else:
        sim.world.trash("f0")
    await sim.sync()
    assert not any([await sim.opens(p, "f0") for p in PEOPLE])
    if share:
        sim.world._mutate("f0", lambda: (sim.world.files["f0"].perms.clear(), sim.world._bump("f0")))
    else:
        del sim.world.drives[OWN]["members"][CAROL]
    if managers == "nobody manages it":
        _nobody_manages(sim)
    if left == "filter":
        sim.config.pop("filters")
    else:
        sim.world._mutate("f0", lambda: sim.world._bump("f0", trashed=False))
    for step in (then, "sync", "full_resync", "sync"):
        await run(sim, step)
        assert await sim.wrong() == [], step
    assert (await sim.record("f0")).id == before


def _person(email: str) -> dict[str, str]:
    return {"type": "user", "role": "reader", "emailAddress": email, "id": f"p-{email}"}


def _back(sim: Sim, file_id: str, **changes: object) -> None:
    """Out of Google's trash, moved meanwhile when ``changes`` says so."""
    sim.world._mutate(file_id, lambda: sim.world._bump(file_id, trashed=False, **changes))


def _trash_with(sim: Sim, folder: str, inside: str) -> None:
    """Drive shows what is in a trashed folder as trashed too; no change is reported for it here."""
    sim.world.files[inside].meta["trashed"] = True
    sim.world.trash(folder)


def _back_with(sim: Sim, folder: str, inside: str, *, reported: bool) -> None:
    sim.world.files[inside].meta["trashed"] = False
    _back(sim, folder)
    if reported:
        _back(sim, inside)


async def _right_from_the_first_run(sim: Sim, then: str, files: list[str] | None = None, **people: object) -> None:
    for step in (then, "sync", "full_resync", "sync"):
        await run(sim, step)
        assert await sim.wrong(files, **people) == [], step


@MANAGERS
@pytest.mark.parametrize("stood", ["in a folder", "at the root"])
async def test_a_file_that_returns_below_a_limited_folder_is_open_to_no_plain_member(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, stood: str, managers: str,
) -> None:
    """Carol, no member of the drive, holds a share of the file and is not shown its folder. Where the file stood before
    it went says nothing of where it is now."""
    own(sim, {ALICE: "reader", BOB: "organizer"})
    sim.world.add_item("F", "F", parent=OWN, mime=FOLDER)
    sim.world.add_item("G", "G", parent=OWN, mime=FOLDER)
    sim.world.files["G"].meta["inheritedPermissionsDisabled"] = True
    of_the_drive = sim.world.member_role

    def member_role(file_id: str, email: str) -> str | None:
        """Below a folder with limited access only a Manager is let in as a member."""
        role = of_the_drive(file_id, email)
        return role if role == "organizer" or all(n.meta["id"] != "G" for n in sim.world._chain(file_id)) else None

    monkeypatch.setattr(sim.world, "member_role", member_role)
    sim.world.add_item("c", "c.txt", parent="F" if stood == "in a folder" else OWN, perms=[_person(CAROL)])
    await sim.sync()
    assert await sim.wrong() == [] and await sim.opens(ALICE, "c")
    sim.world.trash("c")
    await sim.sync()
    if managers == "nobody manages it":
        _nobody_manages(sim)
        await sim.sync()
    _back(sim, "c", parents=["G"])
    await _right_from_the_first_run(sim, "full_resync", ["c"])


@pytest.mark.parametrize(("managers", "then"), [("managers stay", "sync"), ("nobody manages it", "full_resync")])
async def test_a_file_that_returns_elsewhere_leaves_the_access_of_its_old_folder(sim: Sim, managers: str, then: str) -> None:
    own(sim, {ALICE: "reader", BOB: "organizer"})
    sim.world.add_item("F", "F", parent=OWN, mime=FOLDER, perms=[_person(CAROL)])
    sim.world.add_item("G", "G", parent=OWN, mime=FOLDER)
    sim.world.add_item("c", "c.txt", parent="F")
    await sim.sync()
    assert await sim.wrong() == [] and await sim.opens(CAROL, "c")
    sim.world.trash("c")
    await sim.sync()
    if managers == "nobody manages it":
        _nobody_manages(sim)
    _back(sim, "c", parents=["G"])
    await _right_from_the_first_run(sim, then)


@pytest.mark.parametrize(("managers", "then"), [("managers stay", "sync"), ("nobody manages it", "full_resync")])
async def test_a_file_that_returns_in_another_drive_is_open_to_the_people_of_that_one(sim: Sim, managers: str, then: str) -> None:
    own(sim, {ALICE: "reader", CAROL: "reader"})
    sim.world.add_drive("0ATWO", "Two", {ADMIN: "organizer", BOB: "reader"})
    sim.world.add_item("other", "other.txt", parent="0ATWO")
    await sim.sync()
    assert await sim.wrong() == []
    sim.world.trash("f0")
    await sim.sync()
    if managers == "nobody manages it":
        sim.world.drives["0ATWO"]["members"][ADMIN] = "reader"
    _back(sim, "f0", parents=["0ATWO"], driveId="0ATWO")
    await _right_from_the_first_run(sim, then)


@pytest.mark.parametrize("owner", ["another", "another, suspended", "suspended", "deleted"])
async def test_a_my_drive_file_that_returns_is_open_to_whom_its_owner_shares_it_with(sim: Sim, owner: str) -> None:
    """Carol's file, shared with Alice and Bob: it returns as Bob's, or Carol's account is suspended or deleted. Only its
    owner may read who it is shared with."""
    own(sim, {ALICE: "reader", BOB: "organizer"})
    sim.world.add_item("m", "m.txt", parent="root-carol", owner=CAROL, perms=[_person(ALICE), _person(BOB)])
    sim.world.files["m"].perm_access = "sharers"
    await sim.sync()
    assert await sim.wrong(["m"]) == []
    sim.world.trash("m")
    await sim.sync()
    sim.world.unshare("m", BOB)
    if owner.startswith("another"):
        sim.world.unshare("m", ALICE)
        sim.world.files["m"].meta.update(owners=[{"emailAddress": BOB}], parents=["root-bob"])
        sim.world.users[BOB].suspended = owner.endswith("suspended")
        people = (ALICE, CAROL) if owner.endswith("suspended") else PEOPLE
    else:
        people = (ALICE, BOB)
        if owner == "suspended":
            sim.world.users[CAROL].suspended = True
        else:
            sim.world.users.pop(CAROL)
    _back(sim, "m")
    await _right_from_the_first_run(sim, "full_resync", ["m"], people=people)


@pytest.mark.parametrize("then", ["sync", "full_resync"])
@pytest.mark.parametrize("trashed", ["returns", "only moves"])
@pytest.mark.parametrize("owner", ["suspended", "of another account"])
async def test_a_file_that_leaves_a_shared_drive_for_a_personal_one_leaves_the_access_of_its_old_folder(
    sim: Sim, owner: str, trashed: str, then: str,
) -> None:
    """Alice has a share of the file. Drive tells her neither its folder nor a drive, and nobody else is there to read it."""
    own(sim, {BOB: "reader"}, files=0)
    sim.world.add_item("F", "F", parent=OWN, mime=FOLDER)
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(ALICE)])
    boss = CAROL if owner == "suspended" else "boss@partner.org"
    sim.world.add_item("G", "G", parent="root-carol", mime=FOLDER, owner=boss)
    await sim.sync()
    assert await sim.wrong(["c"]) == [] and await sim.opens(BOB, "c")
    if trashed == "returns":
        sim.world.trash("c")
        await sim.sync()
    sim.world.users[CAROL].suspended = True
    sim.world.files["c"].perm_access = "sharers"

    def leave() -> None:
        del sim.world.files["c"].meta["driveId"]
        sim.world._bump("c", trashed=False, parents=["G"], owners=[{"emailAddress": boss}])

    sim.world._mutate("c", leave)
    await _right_from_the_first_run(sim, then, ["c"], people=(ALICE, BOB))


@pytest.mark.parametrize("share", ["group", "person"])
async def test_a_share_that_stayed_returns_with_the_file_when_nobody_manages_its_drive(sim: Sim, share: str) -> None:
    """With a domain or a link the same file stays closed to Carol until somebody may read its sharing."""
    own(sim, {ALICE: "reader", BOB: "organizer"})
    sim.world.add_group("team@example.com", [CAROL])
    sim.world.share("f0", _person(CAROL) if share == "person" else {
        "type": "group", "role": "reader", "emailAddress": "team@example.com"})
    await sim.sync()
    assert await sim.wrong() == []
    sim.world.trash("f0")
    await sim.sync()
    _nobody_manages(sim)
    _back(sim, "f0")
    await _right_from_the_first_run(sim, "full_resync")


@pytest.mark.parametrize("then", ["sync", "full_resync"])
@pytest.mark.parametrize("through", ["its share", "its folder"])
async def test_a_return_that_stops_halfway_opens_the_file_to_nobody_more(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, through: str, then: str,
) -> None:
    """The sync ends right after the file left the trash. Neo4j commits each statement alone here, as it does with its
    transactions switched off; the other stores take the return back."""
    client = getattr(sim.provider, "client", None)
    if alone := hasattr(client, "_explicit_transactions"):
        monkeypatch.setattr(client, "_explicit_transactions", False)
        monkeypatch.setattr(client, "_honour_explicit_requests", False)
    own(sim, {ALICE: "reader", BOB: "organizer"})
    sim.world.add_item("F", "F", parent=OWN, mime=FOLDER, perms=[_person(CAROL)])
    sim.world.add_item("c", "c.txt", parent="F" if through == "its folder" else OWN,
                       perms=[_person(CAROL)] if through == "its share" else [])
    await sim.sync()
    assert await sim.wrong() == [] and await sim.opens(CAROL, "c")
    sim.world.trash("c")
    await sim.sync()
    if through == "its share":
        sim.world.unshare("c", CAROL)
    _back(sim, "c", parents=[OWN])
    restore, stopped = GraphTransactionStore.restore_records, []
    stores = sim.processor.data_store_provider
    transaction = stores.transaction

    async def then_stop(store: GraphTransactionStore, *args: object, **kwargs: object) -> list[str]:
        stopped.append(await restore(store, *args, **kwargs))
        raise asyncio.CancelledError

    def until_the_stop(*args: object, **kwargs: object) -> object:
        if stopped:  # the other people's passes, which this one's end does not stop, write nothing either
            raise asyncio.CancelledError
        return transaction(*args, **kwargs)

    with monkeypatch.context() as during:
        during.setattr(GraphTransactionStore, "restore_records", then_stop)
        during.setattr(stores, "transaction", until_the_stop)
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await sim.sync()
    assert any(stopped) and (await sim.record("c")).is_deleted is not alone
    assert not await sim.opens(CAROL, "c")
    await _right_from_the_first_run(sim, then)


@pytest.mark.parametrize("reported", ["with its file", "alone"])
@pytest.mark.parametrize("where", ["shared drive", "my drive"])
async def test_a_file_returns_with_its_folder_when_drive_reports_it_else_with_the_next_full_sync(
    sim: Sim, where: str, reported: str,
) -> None:
    """Whether Drive reports the files of a folder that comes out of the trash is not documented. Not reported, a file may
    wait for the full sync."""
    place, owner = ({"parent": OWN}, {}) if where == "shared drive" else ({"parent": "root-alice"}, {"owner": ALICE})
    own(sim, {ALICE: "reader", BOB: "organizer"})
    sim.world.add_item("F", "F", mime=FOLDER, perms=[_person(CAROL)], **place, **owner)
    sim.world.add_item("c", "c.txt", parent="F", **owner)
    await sim.sync()
    assert await sim.wrong() == [] and await sim.opens(CAROL, "c")
    _trash_with(sim, "F", "c")
    await sim.sync()
    assert not any([await sim.opens(p, f) for p in PEOPLE for f in ("F", "c")])
    sim.world.unshare("F", CAROL)
    _back_with(sim, "F", "c", reported=reported == "with its file")
    for _ in range(2):
        await sim.sync()
        wrong = await sim.wrong()
        assert wrong == [] or (reported == "alone" and not [w for w in wrong if w.startswith("EXTRA")])
    await _right_from_the_first_run(sim, "full_resync")


async def test_a_file_that_returns_below_a_folder_that_cannot_be_read_yet_opens_to_nobody_more(sim: Sim) -> None:
    """Carol lost the folder while its drive was left out."""
    own(sim, {ALICE: "reader", BOB: "organizer"})
    sim.world.add_item("F", "F", parent=OWN, mime=FOLDER, perms=[_person(CAROL)])
    sim.world.add_item("c", "c.txt", parent="F")
    await sim.sync()
    assert await sim.wrong() == [] and await sim.opens(CAROL, "c")
    sim.config["filters"] = {"sync": {"values": {"drive_ids": {"operator": "not_in", "type": "list", "value": [OWN]}}}}
    await sim.sync()
    sim.world.unshare("F", CAROL)
    sim.config.pop("filters")
    sim.http.fail("GET", "/drive/v3/files/F/permissions", 500, "backendError")
    for step in ("full_resync", "sync"):
        await run(sim, step)
        assert not [w for w in await sim.wrong() if w.startswith("EXTRA")], step
    sim.http.clear_faults()
    await _right_from_the_first_run(sim, "full_resync")


async def _delete_here_and_sync(sim: Sim) -> None:
    await sim.sync()
    assert await sim.opens(ALICE, "f0")
    record = await sim.record("f0")
    with sim.bound():
        await sim.processor.on_records_deleted_cascade([record.id], sim.connector_id, delete_source=DeleteSource.USER)
    sim.world._mutate("f0", lambda: sim.world._bump("f0", name="renamed.txt"))
    for step in ("sync", "full_resync"):
        await run(sim, step)
        assert not await sim.opens(ALICE, "f0") and await sim.opens(ALICE, "f1"), step


async def test_a_file_a_person_deleted_here_stays_away(sim: Sim) -> None:
    own(sim, {ALICE: "reader", BOB: "organizer"})
    await _delete_here_and_sync(sim)


class MyDrive(Sim):
    """Alice's own Drive, by the personal connector she set up."""

    async def seed(self) -> None:
        await super().seed()
        await self.provider.batch_upsert_nodes(
            [{"_key": self.connector_id, "orgId": self.org, "name": "Drive", "type": Connectors.GOOGLE_DRIVE.value,
              "appGroup": "Google Workspace", "scope": "personal", "createdBy": self.user_ids[ALICE], "isActive": True,
              "createdAtTimestamp": TS}], collection=CollectionNames.APPS.value)

    async def _connect(self) -> None:
        if self.connector is None:
            self.world.aliases["oauth:refresh-1"] = ALICE
            self.http.accept_token("access-1", ALICE)
            self.config.update(
                auth={"oauthConfigId": "oauth-app-1", "connectorScope": "personal"},
                credentials={"access_token": "access-1", "refresh_token": "refresh-1",
                             "scope": "https://www.googleapis.com/auth/drive.readonly"})
            config = fakes.FakeConfigService(self.connector_id, self.config, {
                "drive": [{"_id": "oauth-app-1", "config": {"clientId": "client-1", "clientSecret": "secret-1"}}]})
            self.connector = GoogleDriveIndividualConnector(
                logging.getLogger("drive-sim"), self.processor, self.processor.data_store_provider, config,
                self.connector_id, "personal", self.user_ids[ALICE])
            assert await self.connector.init()


@pytest.fixture
async def my_drive(graph: Callable[[str], object], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[MyDrive]:
    org = uuid.uuid4().hex[:24]
    http = fakes.FakeGoogleHttp()
    http.install(monkeypatch)
    async with _org(MyDrive(graph(org), org, http, people=(ALICE,)), hold=False) as world:
        yield world


@pytest.mark.parametrize("then", ["sync", "full_resync"])
@pytest.mark.parametrize("what", ["a file, unchanged", "a file, renamed", "a Google Doc, unchanged", "a folder, unchanged"])
async def test_what_my_drive_takes_out_of_googles_trash_is_back(my_drive: MyDrive, what: str, then: str) -> None:
    """Google raises an item's ``version`` on every change, so also when it goes to the trash and comes out. That is all a
    Google Doc or a folder is compared by; a file has a revision of its content."""
    sim, world = my_drive, my_drive.world
    mime = {"a Google Doc": GDOC, "a folder": FOLDER}.get(what.split(",")[0], "text/plain")
    world.add_item("x", "x", parent="root-alice", owner=ALICE, mime=mime)
    world.add_item("other", "other.txt", parent="root-alice", owner=ALICE)
    if mime == GDOC:
        world.files["x"].revised = "2024-01-01T00:00:00.000Z"
    await sim.sync()
    assert await sim.opens(ALICE, "x") and await sim.opens(ALICE, "other")
    before = (await sim.record("x")).id
    world.trash("x")
    await sim.sync()
    assert not await sim.opens(ALICE, "x")
    name = "renamed" if what.endswith("renamed") else "x"
    world._mutate("x", lambda: world._bump("x", trashed=False, name=name))
    for step in (then, "sync", "full_resync", "sync"):
        await run(sim, step)
        assert await sim.opens(ALICE, "x"), step
    record = await sim.record("x")
    assert (record.id, record.record_name) == (before, name)


@pytest.mark.parametrize("reported", ["with its file", "alone"])
async def test_a_my_drive_file_returns_with_its_folder_when_drive_reports_it(my_drive: MyDrive, reported: str) -> None:
    """Else with the next full sync at the latest."""
    my_drive.world.add_item("F", "F", mime=FOLDER, parent="root-alice", owner=ALICE)
    my_drive.world.add_item("c", "c.txt", parent="F", owner=ALICE)
    await my_drive.sync()
    assert await my_drive.opens(ALICE, "c")
    _trash_with(my_drive, "F", "c")
    await my_drive.sync()
    assert not await my_drive.opens(ALICE, "c")
    _back_with(my_drive, "F", "c", reported=reported == "with its file")
    for _ in range(2):
        await my_drive.sync()
        assert await my_drive.opens(ALICE, "c") or reported == "alone"
    await my_drive.full_resync()
    assert await my_drive.opens(ALICE, "c")


async def test_a_my_drive_file_a_person_deleted_here_stays_away(my_drive: MyDrive) -> None:
    for file_id in ("f0", "f1"):
        my_drive.world.add_item(file_id, f"{file_id}.txt", parent="root-alice", owner=ALICE)
    await _delete_here_and_sync(my_drive)


async def _left_away_then_full_sync(sim: Sim, trash: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The change that brought the file back was read by an earlier version, so no change feed reports it again."""
    world = sim.world
    await sim.sync()
    record = await sim.record("f0")
    world.trash("f0")
    await sim.sync()
    with monkeypatch.context() as earlier:
        for module in (team_connector, individual_connector):
            earlier.setattr(module, "in_connector_trash", lambda _stored: False, raising=False)
        world._mutate("f0", lambda: world._bump("f0", trashed=False))
        await sim.sync()
    if trash == "trash emptied":
        with sim.bound():
            gone = await sim.provider.purge_trashed_records([record.id], sim.org, int(time.time() * 1000) + 86_400_000)
        assert len(gone["purged"]) == 1
    await sim.sync()
    assert not await sim.opens(ALICE, "f0") and await sim.opens(ALICE, "f1"), "a sync of changes alone"
    for step in ("full_resync", "sync"):
        await run(sim, step)
        assert await sim.opens(ALICE, "f0") and await sim.opens(ALICE, "f1"), step
    assert ((await sim.record("f0")).id == record.id) == (trash == "still in the trash")


EMPTIED = pytest.mark.parametrize("trash", ["still in the trash", "trash emptied"])


@EMPTIED
async def test_a_file_an_earlier_version_left_away_is_back_after_a_full_sync(
    sim: Sim, trash: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    own(sim, {ALICE: "reader", BOB: "organizer"})
    await _left_away_then_full_sync(sim, trash, monkeypatch)


@EMPTIED
async def test_a_my_drive_file_an_earlier_version_left_away_is_back_after_a_full_sync(
    my_drive: MyDrive, trash: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for file_id in ("f0", "f1"):
        my_drive.world.add_item(file_id, f"{file_id}.txt", parent="root-alice", owner=ALICE)
    await _left_away_then_full_sync(my_drive, trash, monkeypatch)


def _listing_from_before(sim: Sim, lister: str, drive_id: str | None, row: dict) -> list[bool]:
    """Their next listing still has the item as ``row``. Returns whether that was served."""
    served = []

    def behind(request: fakes.ApiRequest) -> object:
        answer = sim.world._files_list(request)
        if (
            not served and isinstance(answer, dict) and request.identity == lister
            and request.query.get("driveId") == drive_id and request.query.get("q", "").replace(" ", "") == "trashed=false"
        ):
            served.append(True)
            answer["files"] = [*(f for f in answer["files"] if f["id"] != row["id"]), row]
        return answer

    sim.http.route("GET", "/drive/v3/files", behind)
    return served


def _to_another_place(sim: Sim, file_id: str, parent: str, drive_id: str | None) -> None:
    """Into another drive, or into the folder of a person's own. The old drive's feed reports it as well."""
    world, before = sim.world, sim.world.files[file_id].meta.get("driveId")
    owners = {} if drive_id else {"owners": [{"emailAddress": BOB}]}
    world.files[file_id].meta.pop("owners", None)
    world._mutate(file_id, lambda: world._bump(file_id, parents=[parent], driveId=drive_id, **owners))
    if before:
        world.log.append(type(world.log[-1])(len(world.log) + 1, file_id, before, set(world.users)))


@pytest.mark.parametrize(("change", "sharing", "listing"), [
    (change, sharing, listing)
    for change, sharing in [
        ("deleted", "refused"), ("behind a limited folder", "refused"), ("behind a limited folder", "read"),
        *((f"{what} from the root behind a limited folder", s) for what in ("a file", "a folder") for s in ("read", "refused")),
        ("no longer shared", "as it was"), ("to My Drive", "read"),
        *((c, s) for c in ("in another drive", "root to root", "from My Drive", "a folder limited") for s in ("read", "refused")),
    ]
    for listing in ["of a drive read again", "of a full sync"]
    if listing == "of a full sync" or change not in ("no longer shared", "from My Drive", "in another drive", "root to root")
])
async def test_a_listing_that_is_behind_drive_opens_nothing_again(sim: Sim, change: str, sharing: str, listing: str) -> None:
    """One person's listing still has a file as it was before the change, which an earlier run or this one's feed read."""
    world = sim.world
    world.limited_folders_keep_members_out = True
    own(sim, {ALICE: "organizer" if sharing == "read" else "reader", BOB: "reader", CAROL: "reader"}, files=1)
    if sharing == "refused":
        world.drives[OWN]["members"][ADMIN] = "reader"  # nobody manages it, so nobody is told a hidden folder
    world.add_drive("0ATWO", "Two", {BOB: "organizer"})
    world.folder("open", "Open", parent=OWN)
    world.folder("limited", "Limited", parent=OWN)
    world.files["limited"].meta["inheritedPermissionsDisabled"] = True
    world.folder("dir", "Folder", parent="root-bob", owner=BOB, perms=[_person(ALICE)])
    shares = [_person(CAROL)] if "from the root" in change else [_person(BOB)] if sharing == "read" else []
    add = world.folder if change.startswith("a folder from") else world.add_item
    add("f", "f.txt", parent=OWN if "root" in change else "open", perms=shares)
    world.add_item("own", "own.txt", parent="dir", owner=BOB)
    world.add_item("mine", "mine.txt", parent="root-carol", owner=CAROL, perms=[_person(ALICE), _person(BOB)])
    await sim.sync()
    await sim.sync()
    assert await sim.wrong() == []
    file_id, lister, drive_id = {
        "no longer shared": ("mine", ALICE, None), "from My Drive": ("own", BOB, None), "a folder limited": ("open", BOB, OWN),
    }.get(change, ("f", BOB, OWN))
    row = world._for_viewer(world.files[file_id], lister)
    old_list = {"permissions": [
        {"id": f"p-{CAROL}", "type": "user", "role": "owner", "emailAddress": CAROL}, *map(dict, world.files[file_id].perms)
    ]}
    if change == "deleted":
        world.delete(file_id)
    elif change == "no longer shared":
        world.unshare(file_id, ALICE)
    elif change == "a folder limited":
        world._mutate(file_id, lambda: world._bump(file_id, inheritedPermissionsDisabled=True))
    elif change.endswith("behind a limited folder"):
        world.move(file_id, "limited")
    elif change == "to My Drive":
        _to_another_place(sim, file_id, "dir", None)
    else:
        _to_another_place(sim, file_id, "0ATWO", "0ATWO")
    await sim.sync()
    assert not [w for w in await sim.wrong() if w.startswith("EXTRA")]
    if listing == "of a drive read again":
        await sim.connector._read_drive_again(OWN, reseed=True)
    served = _listing_from_before(sim, lister, drive_id, row)
    stale = [sharing == "as it was"]
    sim.http.route("GET", f"/drive/v3/files/({file_id})/permissions", lambda request: (
        old_list if stale[0] and request.identity == lister else world._permissions_list(request)))
    if sharing == "refused":
        sim.http.fail("GET", f"/drive/v3/files/{file_id}/permissions", 403, "insufficientFilePermissions")
    await run(sim, "full sync" if listing == "of a full sync" else "sync")
    assert served
    assert not [w for w in await sim.wrong() if w.startswith("EXTRA")]
    if sharing == "read":  # Bob's own share lets him open it, wherever it is
        assert await sim.wrong([file_id]) == []
    sim.http.clear_faults()
    stale[0] = False
    await sim.sync()
    assert not [w for w in await sim.wrong() if w.startswith("EXTRA")]
    await sim.full_resync()
    assert await sim.wrong([file_id]) == [] and not sim.incomplete


@pytest.mark.parametrize("listing", [
    "from the start, for everybody", "of somebody new to the drive", "of somebody new to the drive, then suspended",
])
async def test_a_removed_file_stays_away_when_the_last_listing_of_the_run_is_behind(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, listing: str,
) -> None:
    """The others' feeds took it away in this run, and nobody may be left who corrects what comes after them."""
    own(sim, {ALICE: "reader", BOB: "reader", CAROL: "reader"})
    await sim.sync()
    await sim.sync()
    assert await sim.wrong() == [] and await sim.opens(ALICE, "f0")
    row, connector = sim.world._for_viewer(sim.world.files["f0"], BOB), sim.connector
    sim.world.delete("f0")
    if listing == "from the start, for everybody":
        await connector._read_drive_again(OWN, reseed=True)
    else:
        await connector.drive_delta_sync_point.delete_sync_point(generate_record_sync_point_key(
            RecordType.DRIVE.value, "drives", f"{sim.world.users[BOB].user_id}_{OWN}"))
    in_batches = connector._process_users_in_batches

    async def bob_last(users: list) -> None:
        await in_batches(sorted(users, key=lambda u: u.email == BOB))

    monkeypatch.setattr(connector, "_process_users_in_batches", bob_last)
    served = _listing_from_before(sim, BOB, OWN, row)
    sim.http.fail("GET", "/drive/v3/files/f0/permissions", 403, "insufficientFilePermissions")
    await sim.sync()
    assert served and not any([await sim.opens(p, "f0") for p in PEOPLE])
    sim.http.clear_faults()
    sim.world.users[BOB].suspended = listing.endswith("suspended")
    for step in ("sync", "sync", "full_resync"):
        await run(sim, step)
        assert not any([await sim.opens(p, "f0") for p in PEOPLE]), step


async def _leaves_the_selected_folder_and_returns(sim: Sim, what: str) -> None:
    world, file_id = sim.world, "x" if what == "a file" else "inside"
    sim.config["filters"] = {"sync": {"values": {"folder_ids": {"operator": "in", "type": "list", "value": ["selected"]}}}}
    for folder, parent in (("selected", "root-alice"), ("elsewhere", "root-alice"), ("dir", "selected")):
        world.add_item(folder, folder, mime=FOLDER, parent=parent, owner=ALICE)
    world.add_item("x", "x.txt", parent="selected", owner=ALICE)
    world.add_item("inside", "inside.txt", parent="dir", owner=ALICE)
    await sim.sync()
    assert await sim.opens(ALICE, "x") and await sim.opens(ALICE, "inside")
    before = (await sim.record(file_id)).id
    moved = "x" if what == "a file" else "dir"
    world.move(moved, "elsewhere")
    await sim.sync()
    assert not await sim.opens(ALICE, moved) and not await sim.opens(ALICE, file_id)
    world.move(moved, "selected")
    for _ in range(2):  # by the change feed alone
        await sim.sync()
        assert await sim.opens(ALICE, moved) and await sim.opens(ALICE, file_id)
    assert (await sim.record(file_id)).id == before
    assert (await sim.record(moved)).parent_external_record_id == "selected"


@pytest.mark.parametrize("what", ["a file", "a folder with a file"])
async def test_what_returns_to_the_selected_folder_is_back_with_the_next_sync(sim: Sim, what: str) -> None:
    await _leaves_the_selected_folder_and_returns(sim, what)


@pytest.mark.parametrize("what", ["a file", "a folder with a file"])
async def test_what_returns_to_the_selected_folder_of_my_drive_is_back_with_the_next_sync(my_drive: MyDrive, what: str) -> None:
    await _leaves_the_selected_folder_and_returns(my_drive, what)


async def _stored(sim: Sim, *files: str) -> str:
    """Where these are stored, who is asked about the drive and what is still to be filed, for a failed assertion's message."""
    async def place(f: str) -> str:
        r = await sim.record(f)
        inherits = await sim.processor.inheritance_when_unreadable(CollectionNames.RECORDS.value, r.id, written_back=False)
        return f"{f}: in {r.parent_external_record_id}, drive {r.external_record_group_id}, inherits {inherits}, trash {in_connector_trash(r)}"

    c = sim.connector
    return "; ".join([*[await place(f) for f in files], f"members {c._drive_member_emails.get(OWN)}",
                      f"to be filed {c._places_owed}", f"failed reads {c._sync_ledger.item_failures}"])


async def _a_folder_filed_nowhere(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """`dir`, with `inside`, has moved from the open folder `mid` to `closed`, a limited one, and is stored in no folder: Bob, who
    has a share on it, is not told where it is, and nobody else can be asked in that run."""
    world = sim.world
    world.limited_folders_keep_members_out = True
    sim.config["filters"] = {"sync": {"values": {"folder_ids": {"operator": "in", "type": "list", "value": ["selected"]}}}}
    own(sim, {ALICE: "organizer", BOB: "reader"}, files=0)
    for folder, parent in (("selected", OWN), ("elsewhere", OWN), ("mid", "selected"), ("closed", "selected")):
        world.folder(folder, folder, parent=parent)
    world.files["closed"].meta["inheritedPermissionsDisabled"] = True
    world.folder("dir", "dir", parent="mid", perms=[_person(BOB)])
    world.add_item("inside", "inside.txt", parent="dir")
    world.add_item("beside", "beside.txt", parent="selected")
    await sim.sync()
    assert (await sim.record("dir")).parent_external_record_id == "mid" and await sim.opens(ALICE, "inside"), (
        f"start: {await _stored(sim, 'mid', 'dir')}")

    in_batches = sim.connector._process_users_in_batches

    async def bob_first(users: list) -> None:
        await in_batches(sorted(users, key=lambda u: u.email != BOB))

    monkeypatch.setattr(sim.connector, "_process_users_in_batches", bob_first)
    world.move("dir", "closed")
    for path in ("/drive/v3/files/dir", "/drive/v3/changes"):
        sim.http.fail("GET", path, 503, "backendError", when=lambda req: world._caller(req) in (ADMIN, ALICE))
    await sim.sync()
    assert (await sim.record("dir")).parent_external_record_id is None, f"start: {await _stored(sim, 'mid', 'dir')}"
    sim.http.clear_faults()


@pytest.mark.parametrize("moved", ["the folder", "the folder above it", "nothing"])
async def test_a_folder_filed_nowhere_that_leaves_the_selection_goes_with_its_file(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, moved: str,
) -> None:
    """Stored in no folder, it does not seem to leave one when the drive's feed names its new place."""
    await _a_folder_filed_nowhere(sim, monkeypatch)
    items = ("dir", "inside")
    if moved != "nothing":
        sim.world.move("dir" if moved == "the folder" else "closed", "elsewhere")
    for step in ("sync", "sync", "full_resync"):
        await run(sim, step)
        records = [await sim.record(f) for f in items]
        found = f"after {step}: {await _stored(sim, 'closed', *items)}"
        if moved == "nothing":
            assert [r.parent_external_record_id for r in records] == ["closed", "dir"], found
            assert await sim.wrong(["dir", "inside"]) == [], found
        else:
            assert all(in_connector_trash(r) for r in records), found
            assert not any([await sim.opens(p, f) for p in PEOPLE for f in items]), found
        assert not in_connector_trash(await sim.record("beside")) and await sim.opens(ALICE, "beside"), step
        assert await sim.wrong(["beside"]) == [], step


def _first_read(sim: Sim, monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    in_batches = sim.connector._process_users_in_batches
    sim.connector.max_concurrent_batches = 1

    async def ordered(users: list) -> None:
        await in_batches(sorted(users, key=lambda u: u.email != first))

    monkeypatch.setattr(sim.connector, "_process_users_in_batches", ordered)


async def _selected_and_closed(sim: Sim, *selected: str) -> None:
    """A file in the selected folder `selected`, beside it the limited folder `closed`, which is not selected."""
    world = sim.world
    world.limited_folders_keep_members_out = True
    sim.config["filters"] = {"sync": {"values": {"folder_ids": {
        "operator": "in", "type": "list", "value": ["selected", *selected]}}}}
    own(sim, {ALICE: "organizer", BOB: "reader"}, files=0)
    for folder, parent in (("above", OWN), ("selected", "above"), ("outer", OWN), ("closed", "outer")):
        world.folder(folder, folder, parent=parent)
    world.files["closed"].meta["inheritedPermissionsDisabled"] = True
    world.add_item("beside", "beside.txt", parent="selected")


@pytest.mark.parametrize("first", [BOB, ALICE])
@pytest.mark.parametrize("share", ["group", "user"])
async def test_a_file_that_leaves_the_selection_goes_whichever_feed_is_read_first(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, share: str, first: str,
) -> None:
    """Bob loses the file with the move, so his feed takes it out of its stored folder; Alice's names its new one."""
    await _selected_and_closed(sim)
    sim.world.add_group("team@example.com", [CAROL])
    address = "team@example.com" if share == "group" else CAROL
    sim.world.add_item("x", "x.txt", parent="selected", perms=[{"type": share, "emailAddress": address, "role": "reader"}])
    await sim.sync()
    assert await sim.opens(CAROL, "x") and await sim.opens(BOB, "x"), await _stored(sim, "x")
    _first_read(sim, monkeypatch, first)
    sim.world.move("x", "closed")
    for step in ("sync", "sync", "full_resync"):
        await run(sim, step)
        assert in_connector_trash(await sim.record("x")), f"after {step}: {await _stored(sim, 'x')}"
        assert not any([await sim.opens(p, "x") for p in PEOPLE]), step
        assert await sim.wrong(["beside"]) == [], step


def _removals(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The records a run takes away, also those a later entry of the same run brings back."""
    remove, removed = sim.processor.on_record_deleted, []

    async def on_record_deleted(record_id: str, *args: object, **kwargs: object) -> object:
        removed.append(record_id)
        return await remove(record_id, *args, **kwargs)

    monkeypatch.setattr(sim.processor, "on_record_deleted", on_record_deleted)
    return removed


async def _filed_nowhere(sim: Sim, file_id: str) -> None:
    record = await sim.record(file_id)
    with sim.bound():
        assert await sim.processor.forget_record_place(record)
    assert (await sim.record(file_id)).parent_external_record_id is None


@pytest.mark.parametrize("what", ["a folder above the selected one", "a folder with a selected one below it"])
async def test_a_folder_filed_nowhere_stays_for_the_selected_one_below_it(sim: Sim, what: str) -> None:
    world, below = sim.world, what.endswith("below it")
    await _selected_and_closed(sim, "also")
    world.folder("dir", "dir", parent="selected")
    world.folder("also", "also", parent="dir")
    world.add_item("inside", "inside.txt", parent="also")
    await sim.sync()
    folder = "dir" if below else "above"
    if await sim.record(folder) is None:
        pytest.fail(f"{folder} is not stored")
    if below:
        await _filed_nowhere(sim, folder)
        world.move("dir", "outer")
    else:
        world.rename("above", "renamed")
    for step in ("sync", "sync", "full_resync"):
        await run(sim, step)
        assert not in_connector_trash(await sim.record("inside")), f"after {step}: {await _stored(sim, folder, 'also', 'inside')}"
        assert await sim.wrong(["beside", "inside"]) == [], step


async def test_a_file_filed_nowhere_waits_while_its_new_folder_cannot_be_read(sim: Sim) -> None:
    await _selected_and_closed(sim)
    sim.world.add_item("x", "x.txt", parent="selected")
    await sim.sync()
    await _filed_nowhere(sim, "x")
    sim.world.move("x", "closed")
    sim.http.fail("GET", "/drive/v3/files/closed", 503, "backendError")
    await sim.sync()
    assert not in_connector_trash(await sim.record("x")), await _stored(sim, "x")
    sim.http.clear_faults()
    await sim.sync()
    assert in_connector_trash(await sim.record("x")), await _stored(sim, "x")


async def test_a_file_filed_nowhere_that_is_back_in_the_selection_stays(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """The entry that names the other folder was read before the file came back."""
    world = sim.world
    await _selected_and_closed(sim)
    world.add_item("x", "x.txt", parent="selected")
    await sim.sync()
    await _filed_nowhere(sim, "x")
    world.move("x", "closed")
    scope, back = sim.connector._apply_folder_scope_to_change, []

    async def comes_back(metadata: dict, *args: object, **kwargs: object) -> list[dict]:
        if metadata["id"] == "x" and not back:
            assert metadata["parents"] == ["closed"]
            world.move("x", "selected")
            back.append("x")
        return await scope(metadata, *args, **kwargs)

    monkeypatch.setattr(sim.connector, "_apply_folder_scope_to_change", comes_back)
    removed = _removals(sim, monkeypatch)
    for step in ("sync", "sync", "full_resync"):
        await run(sim, step)
        assert back and removed == [], f"after {step}: {await _stored(sim, 'x')}"
        assert await sim.wrong(["x", "beside"]) == [], step


async def test_a_file_filed_nowhere_stays_while_nobody_is_shown_its_folder(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its entry then names no folder, which says nothing about where it lies."""
    world = sim.world
    await _selected_and_closed(sim)
    world.add_item("x", "x.txt", parent="selected")
    await sim.sync()
    await _filed_nowhere(sim, "x")
    world.rename("x", "renamed.txt")
    shown, removed = world._for_viewer, _removals(sim, monkeypatch)

    def no_folder(state: object, email: str) -> dict:
        meta = shown(state, email)
        return {k: v for k, v in meta.items() if k != "parents"} if meta.get("id") == "x" else meta

    monkeypatch.setattr(world, "_for_viewer", no_folder)
    await sim.sync()
    assert removed == [] and not in_connector_trash(await sim.record("x")), await _stored(sim, "x")
    monkeypatch.setattr(world, "_for_viewer", shown)
    world.rename("x", "again.txt")
    await sim.sync()
    assert await sim.wrong(["x"]) == [], await _stored(sim, "x")


async def test_a_file_at_the_root_of_a_selected_drive_stays(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    own(sim, {ALICE: "organizer", BOB: "reader"}, files=0)
    sim.config["filters"] = {"sync": {"values": {"folder_ids": {"operator": "in", "type": "list", "value": [OWN]}}}}
    sim.world.add_item("x", "x.txt", parent=OWN)
    await sim.sync()
    assert await sim.opens(BOB, "x"), await _stored(sim, "x")
    await _filed_nowhere_at_root(sim, "x")
    sim.world.rename("x", "renamed.txt")
    removed = _removals(sim, monkeypatch)
    for step in ("sync", "sync", "full_resync"):
        await run(sim, step)
        assert removed == [] and await sim.wrong(["x"]) == [], f"after {step}: {await _stored(sim, 'x')}"


async def _filed_nowhere_at_root(sim: Sim, file_id: str) -> None:
    with sim.bound():
        assert await sim.processor.forget_record_place(await sim.record(file_id))
    assert not await sim.opens(BOB, file_id)


async def test_an_older_entry_of_a_change_feed_brings_no_removed_file_back(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bob's entry is read before the file goes and written after the others' feeds took it away; then he leaves the
    drive, so that his feed corrects nothing."""
    world = sim.world
    own(sim, {ALICE: "reader", BOB: "reader", CAROL: "reader"})
    await sim.sync()
    await sim.sync()
    world.rename("f0", "renamed.txt")
    files, log = copy.deepcopy(world.files), list(world.log)
    world.delete("f0")
    in_batches, served = sim.connector._process_users_in_batches, []

    async def bob_last(users: list) -> None:
        await in_batches(sorted(users, key=lambda u: u.email == BOB))

    def before(request: fakes.ApiRequest) -> object:
        if request.identity != BOB:
            return world._changes_list(request)
        now = world.files, world.log
        world.files, world.log = files, log
        try:
            served.append(world._changes_list(request))
        finally:
            world.files, world.log = now
        return served[-1]

    monkeypatch.setattr(sim.connector, "_process_users_in_batches", bob_last)
    sim.http.route("GET", "/drive/v3/changes", before)
    sim.http.fail("GET", "/drive/v3/files/f0/permissions", 403, "insufficientFilePermissions")
    await sim.sync()
    assert served and not any([await sim.opens(p, "f0") for p in PEOPLE])
    sim.http.route("GET", "/drive/v3/changes", world._changes_list)
    sim.http.clear_faults()
    world.drives[OWN]["members"].pop(BOB)
    for step in ("sync", "sync", "full_resync"):
        await run(sim, step)
        assert not any([await sim.opens(p, "f0") for p in PEOPLE]), step


@pytest.mark.parametrize("unread", [
    "they cannot be read", "the drive is left out of the listing", "only its members are shown the drive",
])
@pytest.mark.parametrize("then", ["sync", "full_resync"])
async def test_a_removed_file_waits_while_the_members_of_its_drive_are_not_known(sim: Sim, then: str, unread: str) -> None:
    """It would be open to the members stored earlier, and Bob is none any more. A drive our domain does not list at all has
    the members who are shown it, so they are known."""
    world = sim.world
    own(sim, {ALICE: "organizer", BOB: "reader"})
    await sim.sync()
    world.trash("f0")
    await sim.sync()
    assert not await sim.opens(BOB, "f0") and await sim.opens(BOB, "f1")
    world.drives[OWN]["members"].pop(BOB)
    if unread == "they cannot be read":
        sim.http.fail("GET", f"/drive/v3/files/{OWN}/permissions", 503, "backendError")
    else:
        def without_it(request: fakes.ApiRequest) -> object:
            answer = world._drives_list(request)
            by_name = "q" in request.query and unread == "the drive is left out of the listing"
            if request.identity == ADMIN and isinstance(answer, dict) and not by_name:
                answer["drives"] = [d for d in answer["drives"] if d["id"] != OWN]
            return answer

        sim.http.route("GET", "/drive/v3/drives", without_it)
    world._mutate("f0", lambda: world._bump("f0", trashed=False))
    await run(sim, then)
    waits = unread != "only its members are shown the drive"
    assert sim.incomplete is waits and not await sim.opens(BOB, "f0") and await sim.opens(ALICE, "f0") is not waits
    sim.http.clear_faults()
    sim.http.route("GET", "/drive/v3/drives", world._drives_list)
    await sim.sync()
    assert await sim.opens(ALICE, "f0") and not await sim.opens(BOB, "f0")


@pytest.mark.parametrize("then", ["sync", "full_resync"])
@pytest.mark.parametrize("unread", ["no answer for now", "refused", "left out of the listing"])
@pytest.mark.parametrize("on", ["the drive", "its folder", "the file", "a My Drive file", "nothing of the file"])
async def test_a_removed_file_waits_while_a_group_that_opens_it_cannot_be_read(sim: Sim, on: str, unread: str, then: str) -> None:
    """The group's stored members are those of an earlier run; Bob has left it since, Carol has not. A group that opens
    nothing of the file holds nothing up."""
    world, team = sim.world, "team@example.com"
    world.add_group(team, [BOB, CAROL])
    share = {"id": "p-team", "type": "group", "role": "reader", "emailAddress": team}
    own(sim, {ALICE: "organizer", **({team: "reader"} if on == "the drive" else {})}, files=1)
    world.folder("dir", "Folder", parent=OWN, perms=[share] if on == "its folder" else [])
    mine = {"parent": "root-alice", "owner": ALICE} if on == "a My Drive file" else {"parent": "dir"}
    world.add_item("x", "x.txt", perms=[share] if on in ("the file", "a My Drive file") else [], **mine)
    world.add_item("other", "other.txt", parent=OWN, perms=[share] if on == "nothing of the file" else [])
    await sim.sync()
    grouped = on != "nothing of the file"
    assert await sim.opens(BOB, "x") is grouped and await sim.wrong() == []
    world.trash("x")
    await sim.sync()
    assert not any([await sim.opens(p, "x") for p in PEOPLE])

    world.groups[team]["members"].remove(BOB)
    members = f"/admin/directory/v1/groups/{team}/members"
    sim.http.fail("GET", members, *((403, "forbidden") if unread == "refused" else (503, "backendError")))
    if unread == "left out of the listing":
        sim.http.route("GET", "/admin/directory/v1/groups", lambda _: {"groups": []})
    world._mutate("x", lambda: world._bump("x", trashed=False))
    for _ in range(2):
        await run(sim, then)
        assert not await sim.opens(BOB, "x")
        assert await sim.opens(ALICE, "x") is not grouped
    sim.http.clear_faults()
    sim.http.route("GET", "/admin/directory/v1/groups", world._admin_groups)
    await sim.sync()
    assert await sim.wrong(["x"]) == [] and await sim.opens(ALICE, "x")
    assert await sim.opens(CAROL, "x") is grouped and not await sim.opens(BOB, "x")


async def _removed_with_a_group_unread(sim: Sim, files: list[str]) -> None:
    """Files the sync removed are back in Drive, in a folder a group opens. Bob left the group, which is not read now."""
    world, team = sim.world, "team@example.com"
    world.add_group(team, [BOB, CAROL])
    own(sim, {ALICE: "organizer"})
    world.folder("dir", "Folder", parent=OWN, perms=[{"id": "p-team", "type": "group", "role": "reader", "emailAddress": team}])
    for file_id in files:
        world.add_item(file_id, f"{file_id}.txt", parent="dir")
    await sim.sync()
    assert await sim.wrong() == []
    for file_id in files:
        world.trash(file_id)
    await sim.sync()
    world.groups[team]["members"].remove(BOB)
    for file_id in files:
        world._mutate(file_id, lambda file_id=file_id: world._bump(file_id, trashed=False))
    sim.http.fail("GET", f"/admin/directory/v1/groups/{team}/members", 503, "backendError")


async def test_a_file_that_waits_and_is_still_to_be_filed_comes_back(sim: Sim) -> None:
    await _removed_with_a_group_unread(sim, ["x"])
    await sim.sync()
    await sim.connector._owe_place("x", OWN, [])  # as when its reader is not told its folder
    await sim.sync()
    assert not any([await sim.opens(person, "x") for person in PEOPLE])
    sim.http.clear_faults()
    await sim.sync()
    assert await sim.opens(ALICE, "x") and await sim.wrong(["x"]) == []


async def test_a_file_removed_here_after_refusals_is_back_once_drive_answers(sim: Sim) -> None:
    """Carol loses it while Drive can't be asked, so whether anyone else opens it stays open for five runs. The refusals
    that follow remove it here, and are more than an item we never stored gets."""
    world = sim.world
    world.add_group("team@example.com", [CAROL])
    own(sim, {ALICE: "reader", BOB: "reader"}, files=0)
    world.folder("dir", "Dir", parent=OWN)
    world.folder("sub", "Sub", parent=OWN)
    world.add_item("x", "x.txt", parent="sub", perms=[{"type": "group", "role": "reader", "emailAddress": "team@example.com", "id": "p-team"}])
    await sim.sync()
    assert await sim.wrong() == [] and await sim.opens(CAROL, "x")
    world._mutate("x", lambda: (world.files["x"].perms.clear(), world._bump("x")))
    world.move("x", "dir")
    sim.http.fail("GET", "/drive/v3/files/x(/permissions)?", 503, "backendError")
    for _ in range(team_connector.MAX_UNRECOGNISED_403_RUNS):
        await sim.sync()
    sim.http.clear_faults()
    sim.http.fail("GET", "/drive/v3/files/x", 403, "insufficientFilePermissions")
    failed = []
    for _ in range(team_connector.MAX_UNRECOGNISED_403_RUNS + 3):
        await sim.sync()
        failed.append(sim.incomplete)
        assert not any([await sim.opens(person, "x") for person in PEOPLE])
    assert failed[-4:] == [False] * 4, f"asked for on, but no failure of the run any more: {failed}"
    assert in_connector_trash(await sim.record("x"))
    del world.drives[OWN]["members"][BOB]
    sim.http.clear_faults()
    await sim.sync()
    assert [p for p in PEOPLE if await sim.opens(p, "x")] == [ALICE] and await sim.wrong() == []


async def test_files_that_wait_hold_nothing_else_up(sim: Sim, monkeypatch: pytest.MonkeyPatch) -> None:
    """More files wait than a drive's list of ids has room for: what else changes in the drive is applied in each run."""
    monkeypatch.setattr(team_connector, "MAX_FAILED_ITEMS", 2)
    waiting = ["x0", "x1", "x2", "x3"]
    await _removed_with_a_group_unread(sim, waiting)
    for gone, new in (("f0", "n0"), ("f1", "n1")):
        sim.world.delete(gone)
        sim.world.add_item(new, f"{new}.txt", parent=OWN)
        await sim.sync()
        assert await sim.opens(ALICE, new) and not await sim.opens(ALICE, gone)
        assert not any([await sim.opens(person, x) for person in PEOPLE for x in waiting])
    sim.http.clear_faults()
    await sim.sync()
    back = [x for x in waiting if await sim.opens(ALICE, x)]
    assert back and await sim.wrong(back) == []
    past = [x for x in waiting if x not in back]
    assert past and not any([await sim.opens(person, x) for person in PEOPLE for x in past]), "only a full sync"
    await sim.full_resync()
    assert await sim.wrong() == []


@pytest.mark.parametrize("change", ["in Drive's trash", "deleted", "in another folder", "in another drive", "in My Drive"])
async def test_what_happens_to_a_file_while_it_waits_is_what_counts(sim: Sim, change: str) -> None:
    """Its kept id is read as Drive has the file then, not as it was when it began to wait."""
    await _removed_with_a_group_unread(sim, ["x"])
    world = sim.world
    world.add_drive("sd-other", "Other drive", {ADMIN: "organizer", CAROL: "reader"})
    world.folder("plain", "Plain", parent=OWN)
    await sim.sync()
    assert not any([await sim.opens(person, "x") for person in PEOPLE])

    async def wrongly() -> list[str]:
        """Who opens it here and should not: nobody opens a file in Drive's trash."""
        if change == "in Drive's trash":
            return [person for person in PEOPLE if await sim.opens(person, "x")]
        return [w for w in await sim.wrong(["x"]) if w.startswith("EXTRA")]

    if change == "in Drive's trash":
        world.trash("x")
    elif change == "deleted":
        world.delete("x")
    elif change == "in another folder":
        world.move("x", "plain")
    else:
        there = ("sd-other", "sd-other") if change == "in another drive" else ("root-bob", None)
        _to_another_place(sim, "x", *there)
    await sim.sync()  # the group cannot be read yet
    assert not await wrongly()
    sim.http.clear_faults()
    await sim.sync()
    assert not await wrongly()
    await sim.full_resync()
    assert not await wrongly() and (change == "in Drive's trash" or await sim.wrong(["x"]) == [])


@pytest.mark.parametrize("folder", ["comes back too", "is new"])
async def test_a_folder_of_files_that_wait_holds_nothing_else_up(
    sim: Sim, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    """The folder waits as well, or is not stored yet, and has more files than a drive's list of ids has room for."""
    monkeypatch.setattr(team_connector, "MAX_FAILED_ITEMS", 2)
    files, world = ["x0", "x1", "x2", "x3"], sim.world
    await _removed_with_a_group_unread(sim, files)
    if folder == "comes back too":
        world.trash("dir")
        await sim.sync()
        world._mutate("dir", lambda: world._bump("dir", trashed=False))
    else:
        world.folder("dir2", "New folder", parent=OWN, perms=world.files["dir"].perms)
    for x in files:
        world._mutate(x, lambda x=x: world._bump(x, parents=["dir" if folder == "comes back too" else "dir2"]))
    for gone, new in (("f0", "n0"), ("f1", "n1")):
        world.delete(gone)
        world.add_item(new, f"{new}.txt", parent=OWN)
        await sim.sync()
        assert await sim.opens(ALICE, new) and not await sim.opens(ALICE, gone)
        assert [w for w in await sim.wrong(files) if w.startswith("EXTRA")] == []
    sim.http.clear_faults()
    await sim.full_resync()
    assert await sim.wrong() == []


async def test_a_new_process_brings_nothing_back_before_it_has_read_the_groups(sim: Sim) -> None:
    await _removed_with_a_group_unread(sim, ["x"])
    sim.http.fail("GET", "/admin/directory/v1/groups", 503, "backendError")
    await sim.restart()
    with pytest.raises(Exception, match="backendError"):
        await sim.sync()
    assert not any([await sim.opens(person, "x") for person in PEOPLE])
    with sim.bound():
        reindexed = await sim.provider.get_records_by_status(sim.org, sim.connector_id, [], limit=100)
    assert reindexed and "x" not in {r.external_record_id for r in reindexed}, "a reindex takes no removed file"
    sim.http.clear_faults()
    await sim.sync()
    assert await sim.wrong() == []


async def _named_by_a_row_from_before(sim: Sim, asked: str) -> None:
    """A listing still has the file our trash holds; Drive is asked for it by id."""
    world = sim.world
    await sim.sync()
    row = world._for_viewer(world.files["f0"], ALICE)
    world.trash("f0")
    await sim.sync()
    assert not await sim.opens(ALICE, "f0")
    if asked == "it is gone":
        world.delete("f0")
        await sim.sync()
    elif asked != "it is in Drive's trash":
        world._mutate("f0", lambda: world._bump("f0", trashed=False))
    if refusal := {
        "no answer for now": (500, "backendError"), "too many requests": (403, "userRateLimitExceeded"),
        "refused for good": (403, "insufficientFilePermissions"),
    }.get(asked):
        sim.http.fail("GET", "/drive/v3/files/f0", *refusal)
    served = _listing_from_before(sim, ALICE, world.files["f0"].meta.get("driveId"), row)
    await sim.full_resync()
    back, later = asked == "it is there", asked in ("no answer for now", "too many requests")
    assert served and await sim.opens(ALICE, "f0") is back and sim.incomplete is later
    sim.http.clear_faults()
    await sim.sync()
    assert await sim.opens(ALICE, "f0") is (back or later) and not sim.incomplete
    await sim.full_resync()
    assert await sim.opens(ALICE, "f0") is (back or later or asked == "refused for good")


ASKED = pytest.mark.parametrize("asked", [
    "it is there", "it is in Drive's trash", "it is gone", "no answer for now", "too many requests", "refused for good",
])


@ASKED
async def test_a_row_from_before_brings_a_file_back_only_when_drive_has_it(sim: Sim, asked: str) -> None:
    own(sim, {ALICE: "organizer", BOB: "reader"})
    await _named_by_a_row_from_before(sim, asked)


@ASKED
async def test_a_row_from_before_brings_a_my_drive_file_back_only_when_drive_has_it(my_drive: MyDrive, asked: str) -> None:
    for file_id in ("f0", "f1"):
        my_drive.world.add_item(file_id, f"{file_id}.txt", parent="root-alice", owner=ALICE)
    await _named_by_a_row_from_before(my_drive, asked)


@pytest.mark.parametrize("members", ["one manages it", "nobody manages it"])
async def test_a_file_somebody_outside_its_drive_brings_back_is_open_to_them_alone_at_first(sim: Sim, members: str) -> None:
    """Carol has a share of the file and is no member of the drive. Only her feed has its return, and nobody she could ask
    lists its sharing."""
    own(sim, {ALICE: "reader", BOB: "reader"})
    if members == "nobody manages it":
        sim.world.drives[OWN]["members"][ADMIN] = "reader"
    sim.world.folder("F", "F", parent=OWN)
    sim.world.add_item("c", "c.txt", parent="F", perms=[_person(CAROL)])
    await sim.sync()
    await sim.sync()
    assert await sim.wrong(["c"]) == []
    sim.world.trash("c")
    await sim.sync()
    assert not any([await sim.opens(p, "c") for p in PEOPLE])
    sim.world._mutate("c", lambda: sim.world._bump("c", trashed=False))
    sim.world.log[-1].affected.intersection_update({CAROL})
    sim.http.fail("GET", "/drive/v3/files/c/permissions", 403, "insufficientFilePermissions")
    for step in ("sync", "sync"):
        await run(sim, step)
        assert [w for w in await sim.wrong(["c"]) if w.startswith("EXTRA")] == [], step
    sim.http.clear_faults()
    await sim.full_resync()
    assert await sim.wrong(["c"]) == []


async def _named_by_a_shortcut(sim: Sim, parent: str) -> None:
    """Drive answers for a file in its trash when it is asked for by id, as the target of a shortcut is."""
    world = sim.world
    world.add_shortcut("link", "Link", parent=parent, owner=ALICE, target_id="f0")
    await sim.sync()
    world.trash("f0")
    await sim.sync()
    assert not await sim.opens(ALICE, "f0")
    world.rename("link", "Old link")
    for step in ("sync", "full_resync"):
        await run(sim, step)
        assert not await sim.opens(ALICE, "f0"), step
    world._mutate("f0", lambda: world._bump("f0", trashed=False))
    await sim.sync()
    assert await sim.opens(ALICE, "f0")


async def test_a_shortcut_brings_no_file_back_that_is_in_drives_trash(sim: Sim) -> None:
    own(sim, {ALICE: "organizer", BOB: "reader"})
    await _named_by_a_shortcut(sim, "root-alice")


async def test_a_shortcut_brings_no_my_drive_file_back_that_is_in_drives_trash(my_drive: MyDrive) -> None:
    my_drive.world.add_item("f0", "f0.txt", parent="root-alice", owner=ALICE)
    await _named_by_a_shortcut(my_drive, "root-alice")
