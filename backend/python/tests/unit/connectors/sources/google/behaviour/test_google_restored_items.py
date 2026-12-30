"""Mail and files restored from Google's trash come back from ours: Gmail and Drive, personal and Workspace.

The connectors, the Google client and the entities processor are real; Google's HTTP is ``GmailWorld`` and
``DriveWorld``, and our store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from drive_world import DRIVE_API, FOLDER, FileState
from test_drive_individual_sync_behaviour import Harness as PersonalDrive
from test_drive_workspace_full_sync_kept import _drives_listed_without
from test_drive_workspace_sync_behaviour import Workspace as WorkspaceDrive
from test_gmail_individual_sync_behaviour import Harness as PersonalGmail
from test_gmail_team_sync_behaviour import Harness as WorkspaceGmail

from app.config.constants.arangodb import RecordRelations
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from google_behaviour_fakes import FakeGoogleHttp

ME = "me@example.com"
ADMIN = "admin@example.com"
ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@example.com"
PARTNER = "dana@partner.org"
_real_sleep = asyncio.sleep


@pytest.fixture(autouse=True)
def no_pacing_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _sleep(_delay: float, *_: object, **__: object) -> None:
        await _real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _sleep)


class _Source:
    """A Google harness whose processor and store are the trash-keeping ones."""

    version_step = 0

    def __init__(self, harness: Any, item: str, delete: Callable[[], None], restore: Callable[[], None]) -> None:  # noqa: ANN401
        self.harness = harness
        self.item = item
        self.delete, self.restore = delete, restore
        self.trash = TrashWorld(harness.config_service.connector_id)
        harness.records, harness.sync_points = self.trash.processor, self.trash.provider

    async def sync(self) -> None:
        await self.harness.sync()
        assert not getattr(self.harness, "incomplete", False)
        assert not self.harness.http.unrouted, self.harness.http.unrouted

    def full_sync_next(self) -> None:
        """Before a full sync the runner drops the checkpoints, but for those a connector stores to be kept."""
        points = self.trash.graph.sync_points
        for key in [key for key, point in points.items() if not point.get("keepOnFullSync")]:
            del points[key]


def _windowed(harness: Any, key: str, after: datetime) -> None:  # noqa: ANN401
    harness.config["filters"] = {"sync": {"values": {
        key: {"operator": "is_after", "type": "datetime", "value": {"start": int(after.timestamp() * 1000), "end": None}},
    }}}


# --- Gmail --------------------------------------------------------------------


def _personal_gmail(http: FakeGoogleHttp, _: dict[str, Any]) -> tuple[Any, str]:
    return PersonalGmail(http, None), ME


def _workspace_gmail(http: FakeGoogleHttp, service_account: dict[str, Any]) -> tuple[Any, str]:
    return WorkspaceGmail(http, None, service_account), ALICE


@pytest.fixture(params=[_personal_gmail, _workspace_gmail], ids=["personal", "workspace"])
async def gmail(
    request: pytest.FixtureRequest, google_http: FakeGoogleHttp, service_account_info: dict[str, Any],
) -> AsyncIterator[_Source]:
    harness, owner = request.param(google_http, service_account_info)
    harness.gmail.deliver(owner, "m1", thread_id="t1", subject="Plan", attachments=[("plan.pdf", "application/pdf", b"%PDF")])
    source = _Source(harness, "m1", lambda: harness.gmail.trash(owner, "m1"), lambda: harness.gmail.untrash(owner, "m1"))
    source.owner = owner
    source.version_step = 1      # a mail is written at the next version every time
    for email in (ME, ALICE, BOB):
        source.trash.add_user(email)
    yield source
    await harness.connector.cleanup()


class TestGmail(RestoredItemContract):
    @pytest.fixture
    def source(self, gmail: _Source) -> _Source:
        return gmail

    async def test_its_attachments_come_back_with_it(self, source: _Source) -> None:
        await self.deleted_at_the_source(source)
        assert source.trash.where("m1~1") == TRASH

        source.restore()
        await source.sync()

        assert source.trash.where("m1~1") == LIVE
        assert source.trash.indexed_again("m1~1")
        assert source.trash.inherits_from("m1~1") == {"m1"}

    async def test_a_reply_reads_the_restored_message_before_it(self, source: _Source) -> None:
        """The reply arrives in the same sync as the restore, and is linked to the message it answers."""
        await self.deleted_at_the_source(source)

        source.harness.gmail.deliver(source.owner, "m2", thread_id="t1", subject="Re: Plan", date_ms=1_700_000_100_000)
        source.restore()
        await source.sync()

        assert [source.trash.where(m) for m in ("m1", "m2")] == [LIVE, LIVE]
        before, reply = (source.trash.row(m)["_key"] for m in ("m1", "m2"))
        assert source.trash.relations(RecordRelations.SIBLING) == {(before, reply)}

    async def test_a_drive_file_it_links_to_comes_back_once_google_describes_it(self, source: _Source) -> None:
        """Google does not answer for the file when the mail returns, so the next sync reads that mail again."""
        gmail, trash, http = source.harness.gmail, source.trash, source.harness.http
        drive = getattr(source.harness, "drive", None) or source.harness.directory
        drive.add_item("deck", "deck.pdf", parent=f"root-{source.owner.split('@')[0]}", owner=source.owner, content=b"%PDF")
        link = "<p><a href='https://drive.google.com/file/d/deck/view?usp=drive_web'>deck</a></p>"
        gmail.deliver(source.owner, "linked", body=link)
        await source.sync()
        [deck] = trash.children("linked")
        gmail.trash(source.owner, "linked")
        await source.sync()
        assert [trash.where(x) for x in ("linked", deck)] == [TRASH, TRASH]

        gmail.untrash(source.owner, "linked")
        http.fail("GET", "/drive/v3/files/deck", 503, "backendError")
        await source.sync()
        assert [trash.where(x) for x in ("linked", deck)] == [LIVE, TRASH]

        http.clear_faults()
        await source.sync()
        assert [trash.where(x) for x in ("linked", deck)] == [LIVE, LIVE]
        assert trash.row(deck)["recordName"] == "deck.pdf"

    async def test_mail_the_received_date_filter_leaves_out_stays(self, source: _Source) -> None:
        await self.deleted_at_the_source(source)
        _windowed(source.harness, "received_date", datetime.now(timezone.utc) - timedelta(days=1))      # m1 is years old

        source.restore()
        await source.sync()

        assert source.trash.where("m1") == TRASH
        assert source.trash.events == []

    async def test_an_expired_history_reads_the_mailbox_again_and_restores_it(self, source: _Source) -> None:
        await self.deleted_at_the_source(source)

        source.restore()
        source.harness.gmail.expire_history_before_now(source.owner)
        source.harness.gmail.mailboxes[source.owner].history_floor += 1
        await source.sync()

        assert source.trash.where("m1") == LIVE


# --- Drive --------------------------------------------------------------------


def _drive_source(harness: Any, owner: str) -> _Source:  # noqa: ANN401
    root = f"root-{owner.split('@')[0]}"
    harness.world.add_item("f1", "plan.txt", parent=root, owner=owner)
    source = _Source(harness, "f1", lambda: harness.world.trash("f1"), lambda: harness.world.untrash("f1"))
    source.owner, source.root = owner, root
    for email in (ME, ALICE, BOB, CAROL):
        source.trash.add_user(email)
    return source


@pytest.fixture
async def personal_drive(google_http: FakeGoogleHttp) -> AsyncIterator[_Source]:
    source = _drive_source(PersonalDrive(google_http, None, None), ME)
    yield source
    await source.harness.connector.cleanup()


class _Unused:
    """Takes the active users a ``Workspace`` stages on its processor; ours reads them from the store."""


@pytest.fixture
async def workspace_drive(google_http: FakeGoogleHttp, service_account_info: dict[str, Any]) -> AsyncIterator[_Source]:
    harness = WorkspaceDrive(google_http, _Unused(), None, service_account_info)
    harness.world.add_user(CAROL)
    source = _drive_source(harness, ALICE)
    yield source
    await source.harness.connector.cleanup()


class _DriveStories(RestoredItemContract):
    """What both Drive connectors do, beyond the contract."""

    async def test_a_file_a_filter_now_leaves_out_stays(self, source: _Source) -> None:
        await self.deleted_at_the_source(source)
        source.harness.filters(file_extensions={"operator": "not_in", "type": "list", "value": ["txt"]})

        source.restore()
        await source.sync()

        assert source.trash.where("f1") == TRASH
        assert source.trash.events == []

    async def test_a_file_renamed_and_restored_comes_back_under_its_new_name(self, source: _Source) -> None:
        await self.deleted_at_the_source(source)

        source.restore()
        source.harness.world.rename("f1", "final.txt")
        await source.sync()

        assert source.trash.where("f1") == LIVE
        assert source.trash.row("f1")["recordName"] == "final.txt"

    async def test_a_shortcut_does_not_bring_back_a_file_that_is_still_in_drives_trash(self, source: _Source) -> None:
        """Drive answers for a file in its trash when it is asked for by id, and so is the target of a shortcut."""
        world = source.harness.world
        world.add_shortcut("link", "Link to plan", parent=source.root, owner=source.owner, target_id="f1")
        await self.deleted_at_the_source(source)

        world.rename("link", "Old plan")      # the shortcut changed, so its target is read again
        await source.sync()
        assert source.trash.where("f1") == TRASH

        source.restore()
        await source.sync()
        assert source.trash.where("f1") == LIVE

    async def test_a_folder_moved_back_into_the_selected_folders_brings_its_files(self, source: _Source) -> None:
        world, trash = source.harness.world, source.trash
        for folder in ("picked", "elsewhere"):
            world.folder(folder, folder, parent=source.root, owner=source.owner)
        world.folder("box", "box", parent="picked", owner=source.owner)
        world.add_item("inside", "inside.txt", parent="box", owner=source.owner)
        source.harness.filters(folder_ids={"operator": "in", "type": "list", "value": ["picked"]})
        await source.sync()
        assert [trash.where(x) for x in ("box", "inside")] == [LIVE, LIVE]

        world.move("box", "elsewhere")
        await source.sync()
        assert [trash.where(x) for x in ("box", "inside")] == [TRASH, TRASH]

        world.move("box", "picked")      # Drive reports the folder alone
        await source.sync()
        assert [trash.where(x) for x in ("box", "inside")] == [LIVE, LIVE]


class TestPersonalDrive(_DriveStories):
    @pytest.fixture
    def source(self, personal_drive: _Source) -> _Source:
        return personal_drive


class TestWorkspaceDrive(_DriveStories):
    @pytest.fixture
    def source(self, workspace_drive: _Source) -> _Source:
        return workspace_drive

    @staticmethod
    def _share(source: _Source, *readers: str) -> None:
        for email in readers:
            source.harness.world.share("f1", {"type": "user", "role": "reader", "emailAddress": email})

    async def test_a_reader_removed_at_the_source_while_it_was_in_the_trash_stays_removed(self, source: _Source) -> None:
        self._share(source, BOB, CAROL)
        await self.deleted_at_the_source(source)
        assert source.trash.readers("f1") == {ALICE, BOB, CAROL}

        source.harness.world.unshare("f1", CAROL)
        source.restore()
        await source.sync()

        assert source.trash.where("f1") == LIVE
        assert source.trash.readers("f1") == {ALICE, BOB}

    async def test_read_by_someone_who_cannot_see_the_sharing_it_comes_back_with_their_access_alone(
        self, source: _Source,
    ) -> None:
        """The owner is outside the workspace, so nobody can read the file's list. What was stored before may name
        someone removed since: only the reader who opens it now is known to have access."""
        world = source.harness.world
        world.files["ext-root"] = FileState(
            {"id": "ext-root", "name": "My Drive", "mimeType": FOLDER, "owners": [{"emailAddress": PARTNER}], "parents": []}
        )
        world.add_item("ext", "partner.txt", parent="ext-root", owner=PARTNER)
        world.share("ext", {"type": "user", "role": "reader", "emailAddress": BOB})
        world.files["ext"].perm_access = "sharers"      # a reader gets a refusal for the list
        await source.sync()
        source.trash.settle()
        assert source.trash.where("ext") == LIVE
        assert source.trash.readers("ext") == {BOB}

        world.trash("ext")
        await source.sync()
        assert source.trash.where("ext") == TRASH
        source.trash.grant("ext", self.REVOKED)
        world.untrash("ext")
        await source.sync()

        assert source.trash.where("ext") == LIVE
        assert source.trash.readers("ext") == {BOB}

    async def test_a_reader_who_syncs_first_does_not_keep_the_others_out(self, source: _Source) -> None:
        """Whoever is synced first restores it. The owner's sync reads the whole list, so the order does not show."""
        self._share(source, BOB, CAROL)
        source.harness.world.files["f1"].perm_access = "sharers"      # a reader gets a refusal for the list
        await self.deleted_at_the_source(source)

        source.restore()
        await source.sync()

        assert source.trash.where("f1") == LIVE
        assert source.trash.readers("f1") == {ALICE, BOB, CAROL}

    @pytest.mark.parametrize("unread", [
        "they cannot be read", "the drive is left out of the listing", "it is left out in a full sync",
    ])
    async def test_a_file_waits_while_the_members_of_its_shared_drive_are_unknown(self, source: _Source, unread: str) -> None:
        """A file inherits its shared drive, which keeps the members it had when it is not written in a sync. Bob may be
        out of the drive by now."""
        world, trash, http = source.harness.world, source.trash, source.harness.http
        world.add_drive("team", "Team", {ALICE: "organizer", BOB: "reader"})
        world.add_item("roadmap", "roadmap.txt", parent="team", drive_id="team")
        await source.sync()
        world.trash("roadmap")
        await source.sync()
        assert trash.where("roadmap") == TRASH
        assert trash.group_readers("team") == {ALICE, BOB}

        del world.drives["team"]["members"][BOB]
        if unread == "they cannot be read":
            http.fail("GET", "/drive/v3/files/team/permissions", 503, "backendError")
        else:
            _drives_listed_without(source.harness, "team")
        if unread == "it is left out in a full sync":
            source.full_sync_next()
        world.untrash("roadmap")
        await source.harness.sync()
        assert trash.group_readers("team") == {ALICE, BOB}
        assert trash.where("roadmap") == TRASH
        assert source.harness.incomplete

        http.clear_faults()
        http.route("GET", f"{DRIVE_API}/drives", world._drives_list)
        await source.sync()
        assert trash.group_readers("team") == {ALICE}
        assert trash.where("roadmap") == LIVE
        assert trash.inherits_from("roadmap") == {"team"}

    @pytest.mark.parametrize("unknown", ["whose drive it is", "its members cannot be written"])
    async def test_a_file_waits_while_the_members_of_another_organizations_drive_are_unknown(
        self, source: _Source, unknown: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Such a drive has as members the users whose own listing shows it. Bob's does not any more."""
        world, trash, http = source.harness.world, source.trash, source.harness.http
        world.add_drive("partner", "Partner", {ALICE: "reader", BOB: "reader"})
        world.drives["partner"]["foreign"] = True
        world.add_item("offer", "offer.txt", parent="partner", drive_id="partner")
        await source.sync()
        world.trash("offer")
        await source.sync()
        assert trash.where("offer") == TRASH
        assert trash.group_readers("partner") == {ALICE, BOB}

        del world.drives["partner"]["members"][BOB]
        if unknown == "whose drive it is":
            http.fail("GET", "/drive/v3/drives/partner", 503, "backendError")
        world.untrash("offer")
        with monkeypatch.context() as patched:
            if unknown == "its members cannot be written":
                patched.setattr(
                    source.harness.connector, "_write_foreign_drive", AsyncMock(side_effect=RuntimeError("store down"))
                )
            await source.harness.sync()
        assert trash.group_readers("partner") == {ALICE, BOB}
        assert trash.where("offer") == TRASH
        assert source.harness.incomplete

        http.clear_faults()
        await source.sync()
        assert trash.group_readers("partner") == {ALICE}
        assert trash.where("offer") == LIVE

    async def test_a_my_drive_folder_brings_its_files(self, source: _Source) -> None:
        world, trash = source.harness.world, source.trash
        world.add_item("box", "box", parent=source.root, owner=source.owner, mime=FOLDER, content=b"")
        world.add_item("inside", "inside.txt", parent="box", owner=source.owner)
        await source.sync()
        world.trash("box")
        await source.sync()
        assert [trash.where(x) for x in ("box", "inside")] == [TRASH, TRASH]

        world.untrash("box")      # the folder alone is reported
        await source.sync()

        assert [trash.where(x) for x in ("box", "inside")] == [LIVE, LIVE]
