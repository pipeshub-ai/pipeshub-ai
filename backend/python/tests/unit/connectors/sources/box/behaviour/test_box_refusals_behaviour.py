"""What a refusal from Box means: about the item, about one account, or about the app.

Box answers 403 for reasons that have nothing to do with the item asked for: the app lost a scope, the network is not
accepted, an account has new terms to accept. Taken as "this item is closed to this user", such an answer loses every
change made meanwhile. So a refusal is judged first (``BoxDataSource._judge_refusal``), then whose trouble it is is found
out (``BoxConnector._settle_refused_as_user``):

- **the item's:** settled, as before: a removal of access it stands for is applied in the same run;
- **the app's:** nothing is settled. The run ends failed and names it, and what it would have read is read once Box
  allows it;
- **one account's:** the rest of Box is read as ever, and a full sync still takes away what others may no longer see. What
  that account alone reads is kept for it, and is read again once Box allows it.

What Box lets a person read is worked out from the fake Box alone (``box_walk_worlds.box_reads``).
"""

from __future__ import annotations

import asyncio
import logging
import random
from contextlib import suppress
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
    run_failed,
    run_may_fail,
)
from box_walk_worlds import add, differences, mail
from box_walk_worlds import platform_full_sync_ends as platform_full_sync

from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.sync import sync_runner
from app.connectors.sources.box import connector as box_connector
from app.connectors.sources.box.events import (
    ACCOUNT_REFUSED,
    LISTING_REFUSED,
    MAX_MARK_ATTEMPTS,
    OWNER_WALK,
)
from app.connectors.sources.box.walk import BoxWalk

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.sources.box.connector import BoxConnector

ANN, BOB, CID, DAN = "u-ann", "u-bob", "u-cid", "u-dan"
EVERYONE = [ANN, BOB, CID, DAN]
DOCS, OLD, FINANCE, BOBS, TEAM, DANS = "1001", "1003", "1002", "1004", "1005", "1006"
PLAN, KEPT, BUDGET, NOTES, MINUTES, OWN = "2001", "2003", "2002", "2004", "2005", "2006"
# Box's code for an item someone lost, and for a token without the right scope alike.
AMBIGUOUS = "access_denied_insufficient_permissions"
OF_THE_APP = ["insufficient_scope", "access_from_location_blocked", AMBIGUOUS]
# How Box refuses to let the app act as one active account.
OF_ONE_ACCOUNT = {
    "a 401 As-User": None,
    "a password to reset": (400, "password_reset_required"),
    "terms to accept": (400, "terms_of_service_required"),
    "an email to confirm": (403, "user_email_confirmation_required"),
    "a blocked location": (403, "access_from_location_blocked"),
    "no reason given": (403, AMBIGUOUS),
}
MARKS_PATH = f"/services/connectors/{CONNECTOR_ID}/box/marks"


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    monkeypatch.setattr(BaseConnector, "_notification_cache", {})


def company(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """Docs (ann's, bob reads it) holds Old and plan.pdf; Finance (ann's, cid reads it) holds budget.xlsx; Bob's holds
    notes.txt; Team (ann's, for the group cid is in) holds minutes.txt; Dan's holds own.txt, which nobody else reads."""
    api.resolves_groups = True
    api.reports_has_collaborations = True
    for user in EVERYONE:
        add(api, db, user)
    api.add_group("g-team", "Team", (CID,))
    for folder, name, owner, parent in (
        (DOCS, "Docs", ANN, "0"), (OLD, "Old", ANN, DOCS), (FINANCE, "Finance", ANN, "0"), (BOBS, "Bob's", BOB, "0"),
        (TEAM, "Team", ANN, "0"), (DANS, "Dan's", DAN, "0"),
    ):
        api.add_folder(folder, name, owner, parent=parent)
    for file, name, owner, parent in (
        (PLAN, "plan.pdf", ANN, DOCS), (KEPT, "kept.pdf", ANN, OLD), (BUDGET, "budget.xlsx", ANN, FINANCE),
        (NOTES, "notes.txt", BOB, BOBS), (MINUTES, "minutes.txt", ANN, TEAM), (OWN, "own.txt", DAN, DANS),
    ):
        api.add_file(file, name, owner, parent=parent)
    api.collaborate(DOCS, BOB)
    api.collaborate(FINANCE, CID)
    api.collaborate(TEAM, "g-team", kind="group")


def mini(api: FakeBoxApi, user: str) -> dict[str, Any]:
    return {"type": "user", "id": user, "login": api.users[user]["login"], "name": api.users[user]["name"]}


def tell(api: FakeBoxApi, event_type: str, item_id: str, by: str = ANN) -> None:
    """Box logs a change of an item."""
    item = api.items.get(item_id) or api.trash_bin[item_id]
    api.add_event(event_type, {
        "item_type": item["type"], "item_id": item_id, "item_name": item["name"],
        "parent": {"type": "folder", "id": item["parent"]}, "owned_by": mini(api, item["owner"]),
    }, created_by=mini(api, by))


def tell_share(api: FakeBoxApi, event_type: str, item_id: str, grantee: str, role: str = "Viewer") -> None:
    item, kind = api.items[item_id], "group" if grantee in api.groups else "user"
    api.add_event(event_type, {
        f"{item['type']}_id": item_id, f"{item['type']}_name": item["name"], f"{kind}_id": grantee, f"{kind}_name": grantee,
        "parent": {"type": "folder", "id": item["parent"]}, "owned_by": mini(api, item["owner"]),
    }, created_by=mini(api, item["owner"]), additional_details={"role": role})


def unshare(api: FakeBoxApi, item_id: str, grantee: str) -> None:
    api.collaborations[item_id] = [c for c in api.collaborations[item_id] if c["accessible_by"]["id"] != grantee]


def move(api: FakeBoxApi, item_id: str, folder: str, *, told: bool = True) -> None:
    """Into another folder, which re-owns it and what is under it when the folder is someone else's."""
    owner, below, grew = (api.items[folder]["owner"] if folder != "0" else api.items[item_id]["owner"]), {item_id}, True
    while grew:
        more = {i for i, it in api.items.items() if it["parent"] in below} - below
        below, grew = below | more, bool(more)
    for i in below:
        api.items[i]["owner"] = owner
    api.items[item_id]["parent"] = folder
    if told:
        tell(api, "MOVE", item_id)


# ---- the changes of one hour, each as Box makes and logs it ---------------------------------------------------------


def rename(api: FakeBoxApi) -> None:
    api.items[PLAN]["name"] = "plan-v2.pdf"
    tell(api, "RENAME", PLAN)


def new_version(api: FakeBoxApi) -> None:
    api.items[PLAN].update(sha1="sha-v2", version=2, etag="1")
    tell(api, "UPLOAD", PLAN)


def new_file(api: FakeBoxApi) -> None:
    api.add_file("2101", "new.pdf", ANN, parent=DOCS)
    tell(api, "UPLOAD", "2101")


def new_folder(api: FakeBoxApi) -> None:
    api.add_folder("1101", "New", ANN, parent=DOCS)
    api.add_file("2102", "inside.pdf", ANN, parent="1101")
    tell(api, "UPLOAD", "1101")


def trashed(api: FakeBoxApi) -> None:
    api.trash(OLD)
    tell(api, "DELETE", OLD)


def invited(api: FakeBoxApi) -> None:
    api.collaborate(DOCS, CID)
    tell_share(api, "COLLABORATION_INVITE", DOCS, CID)


def group_invited(api: FakeBoxApi) -> None:
    api.collaborate(PLAN, "g-team", kind="group")
    tell_share(api, "COLLABORATION_INVITE", PLAN, "g-team")


def share_removed(api: FakeBoxApi) -> None:
    unshare(api, DOCS, BOB)
    tell_share(api, "COLLABORATION_REMOVE", DOCS, BOB)


def made_an_uploader(api: FakeBoxApi) -> None:
    api.collaborations[DOCS][0]["role"] = "uploader"
    tell_share(api, "COLLABORATION_ROLE_CHANGE", DOCS, BOB, role="Uploader")


def joined_the_group(api: FakeBoxApi) -> None:
    api.memberships["g-team"].append(BOB)
    api.add_event("GROUP_ADD_USER", mini(api, BOB), additional_details={"group_id": "g-team", "group_name": "Team"})


def left_the_group(api: FakeBoxApi) -> None:
    api.memberships["g-team"].remove(CID)
    api.add_event("GROUP_REMOVE_USER", mini(api, CID), additional_details={"group_id": "g-team", "group_name": "Team"})


CHANGES: dict[str, Callable[[FakeBoxApi], None]] = {
    "a file moved into another shared folder": lambda api: move(api, PLAN, FINANCE),
    "a file moved to the top": lambda api: move(api, PLAN, "0"),
    "a file moved deeper in the share": lambda api: move(api, PLAN, OLD),
    "a file moved into someone else's folder": lambda api: move(api, PLAN, BOBS),
    "a folder moved into another shared folder": lambda api: move(api, OLD, FINANCE),
    "a folder moved into someone else's folder": lambda api: move(api, OLD, BOBS),
    "a file renamed": rename,
    "a new version": new_version,
    "a new file": new_file,
    "a new folder with a file": new_folder,
    "a folder trashed": trashed,
    "a colleague invited": invited,
    "a group invited": group_invited,
    "a share removed": share_removed,
    "a reader made an uploader": made_an_uploader,
    "someone joined a group": joined_the_group,
    "someone left a group": left_the_group,
}


def stored_as_in_box(api: FakeBoxApi, db: FakeBoxRecordsDb) -> dict[str, tuple[Any, Any]]:
    """Every live record whose name, folder or content is not Box's: what is stored, and what Box has."""
    wrong = {}
    for item_id, record in db.records.items():
        if not db.live(item_id):
            continue
        item = api.items.get(item_id)
        have = (record.record_name, record.parent_external_record_id, record.external_revision_id)
        want = None if item is None else (
            item["name"], None if item["parent"] == "0" else item["parent"],
            item["sha1"] if item["type"] == "file" else item["etag"],
        )
        if have != want:
            wrong[item_id] = (have, want)
    return wrong


def marks(checkpoints: FakeCheckpointStore) -> dict[str, dict[str, Any]]:
    return {f"{m['kind']}:{m['id']}": m for m in (checkpoints.kv.get(MARKS_PATH) or {}).get("marks") or []}


def with_broker(connector: BoxConnector) -> AsyncMock:
    publish = AsyncMock(return_value=True)
    connector._notification_service = SimpleNamespace(publish_notification=publish)
    return publish


async def told(connector: BoxConnector, publish: AsyncMock) -> list[str]:
    await asyncio.gather(*list(connector._background_tasks))
    return [c.kwargs["message"] for c in publish.await_args_list]


def content_reads(api: FakeBoxApi, since: int = 0, as_user: str | None = None) -> list[str]:
    return [r.path for r in api.requests[since:] if r.path.startswith(("/2.0/files/", "/2.0/folders/"))
            and (as_user is None or r.as_user == as_user)]


async def synced(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    """The company, after a full sync and an ordinary run: PipesHub shows what Box does."""
    company(api, db)
    connector = await ready_connector(db, checkpoints)
    await platform_full_sync(connector, checkpoints, db)
    await connector.run_sync()
    assert differences(api, db, EVERYONE) == {} and stored_as_in_box(api, db) == {}
    return connector


class TestAChangeInAnHourInWhichBoxRefusesTheApp:
    """The app loses a scope, or its network is not accepted, for one hourly run. Then Box answers again."""

    @pytest.mark.parametrize("code", OF_THE_APP)
    @pytest.mark.parametrize("change", list(CHANGES))
    async def test_the_change_is_applied_by_the_next_run(self, box_api, db, checkpoints, change, code) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.refuse_content(code)
        CHANGES[change](box_api)
        assert differences(box_api, db, EVERYONE) or stored_as_in_box(box_api, db), "the change changes nothing"

        await run_may_fail(connector.run_sync())
        box_api.allow_content()
        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {}
        assert stored_as_in_box(box_api, db) == {}
        assert marks(checkpoints) == {}

    @pytest.mark.parametrize("code", OF_THE_APP)
    async def test_nothing_is_lost_wherever_in_a_run_the_refusal_begins(self, box_api, db, checkpoints, code) -> None:
        """Every change at once, and Box refuses the app from the first content read of the run on, or from the second,
        and so on until the run reads no more."""
        for after in range(200):
            box_api.__init__()
            db.__init__()
            checkpoints.__init__()
            connector = await synced(box_api, db, checkpoints)
            for change in ("a file moved into another shared folder", "a folder moved into someone else's folder",
                           "a new file", "a new folder with a file", "a colleague invited", "someone joined a group"):
                CHANGES[change](box_api)
            before = len(box_api.requests)
            box_api.refuse_content(code, after=after)
            finished = await run_may_fail(connector.run_sync())
            reads = len(content_reads(box_api, before))
            box_api.allow_content()

            await connector.run_sync()

            assert differences(box_api, db, EVERYONE) == {}, f"refused after {after} reads"
            assert stored_as_in_box(box_api, db) == {}, f"refused after {after} reads"
            if finished and reads <= after:
                break
        assert after > 10, "the run read less than this test needs"

    @pytest.mark.parametrize("change", list(CHANGES))
    async def test_nor_when_its_network_is_refused_altogether(self, box_api, db, checkpoints, change) -> None:
        """Box takes no call from this network: users, groups and events are refused with the files."""
        connector = await synced(box_api, db, checkpoints)
        blocked = "access_from_location_blocked"
        for path in ("/2.0/users", "/2.0/groups", "/2.0/groups/g-team/memberships", "/2.0/events"):
            box_api.fail("GET", path, 403, times=1000, code=blocked)
        box_api.refuse_content(blocked)
        CHANGES[change](box_api)

        await run_may_fail(connector.run_sync())
        box_api.faults.clear()
        box_api.allow_content()
        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and stored_as_in_box(box_api, db) == {}
        assert marks(checkpoints) == {}

    async def test_a_share_with_a_group_made_while_groups_are_refused_reaches_it(self, box_api, db, checkpoints) -> None:
        """The app may read files but not groups for an hour. Finance is shared with a group made in that hour."""
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/groups", 403, times=1000, code="insufficient_scope")
        box_api.fail("GET", "/2.0/groups/g-new/memberships", 403, times=1000, code="insufficient_scope")
        box_api.add_group("g-new", "New", (DAN,))
        box_api.collaborate(FINANCE, "g-new", kind="group")
        tell_share(box_api, "COLLABORATION_INVITE", FINANCE, "g-new")

        await run_may_fail(connector.run_sync())
        box_api.faults.clear()
        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    async def test_what_a_full_sync_could_not_read_is_neither_lost_nor_taken_away(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        CHANGES["a file moved into another shared folder"](box_api)
        before = {u: db.readable(mail(u)) for u in EVERYONE}
        box_api.refuse_content(AMBIGUOUS)

        await run_may_fail(platform_full_sync(connector, checkpoints, db))

        assert {u: db.readable(mail(u)) for u in EVERYONE} == before
        box_api.allow_content()
        await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {}

    async def test_a_share_taken_away_meanwhile_ends_in_the_same_run(self, box_api, db, checkpoints) -> None:
        """The stream names who lost what, so that needs no read of content."""
        connector = await synced(box_api, db, checkpoints)
        box_api.refuse_content("insufficient_scope")
        share_removed(box_api)

        await run_failed(connector)

        assert PLAN not in db.readable(mail(BOB))

    async def test_a_long_refusal_counts_no_try_and_costs_no_read_of_each_change(self, box_api, db, checkpoints) -> None:
        """A week of hourly runs. The changes are applied by the first run after it, not spaced out as ones that fail."""
        connector = await synced(box_api, db, checkpoints)
        for n in range(30):
            box_api.add_file(f"31{n:02}", f"file-{n}.pdf", ANN, parent=DOCS)
            tell(box_api, "UPLOAD", f"31{n:02}")
        box_api.refuse_content("insufficient_scope")
        await run_failed(connector)
        before = len(box_api.requests)
        for _ in range(24 * 7):
            await run_failed(connector)

        assert {m["attempts"] for m in marks(checkpoints).values()} == {0} and len(marks(checkpoints)) == 30
        assert len(content_reads(box_api, before)) == 24 * 7, "each run asks once, and stops there"
        box_api.allow_content()
        await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    @pytest.mark.parametrize("code", OF_THE_APP)
    async def test_the_run_fails_and_the_admin_is_told_once_what_box_refuses(self, box_api, db, checkpoints, code) -> None:
        connector = await synced(box_api, db, checkpoints)
        publish = with_broker(connector)
        box_api.refuse_content(code)
        rename(box_api)

        for _ in range(3):
            assert "reads of files and folders" in await run_failed(connector)

        [message] = await told(connector, publish)
        assert f"HTTP 403, Box code {code}" in message and "@" not in message

    async def test_when_box_only_fails_nobody_is_told_the_app_is_refused(self, box_api, db, checkpoints) -> None:
        """Box refuses ann's file, and then cannot say whether it refuses her everything: nothing is settled or claimed."""
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", f"/2.0/files/{PLAN}", 403, times=1, code=AMBIGUOUS, as_user=ANN)
        box_api.fail("GET", "/2.0/folders/0", 503, times=50, as_user=ANN)
        rename(box_api)

        await connector.run_sync()

        assert list(marks(checkpoints)) == [f"item:{PLAN}"] and connector._run_failures == {}
        box_api.faults.clear()
        await connector.run_sync()
        assert stored_as_in_box(box_api, db) == {}


class TestARefusalAboutTheItem:
    """Box's own answer about an item (it is closed to this account, or gone) is still applied in the run that gets it."""

    @pytest.mark.parametrize("status,code", [(403, AMBIGUOUS), (403, "forbidden_by_policy"), (404, "not_found")])
    async def test_a_change_of_an_item_closed_to_its_readers_is_settled_at_once(
        self, box_api, db, checkpoints, status, code,
    ) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", f"/2.0/files/{PLAN}", status, times=10_000, code=code)
        rename(box_api)
        before = len(box_api.requests)

        await connector.run_sync()

        assert marks(checkpoints) == {} and connector._run_failures == {} and connector._run_notes == {}
        asked = content_reads(box_api, before)
        assert asked.count("/2.0/folders/0") == (2 if status == 403 else 0), "All Files, once for each who was refused"

    @pytest.mark.parametrize("status,code", [(403, AMBIGUOUS), (403, "forbidden_by_policy"), (404, "not_found")])
    async def test_a_full_sync_takes_away_an_item_box_closed_to_everyone(
        self, box_api, db, checkpoints, status, code,
    ) -> None:
        """plan.pdf left Docs with no event, and Box answers so for it to whoever asks."""
        connector = await synced(box_api, db, checkpoints)
        assert PLAN in db.readable(mail(BOB))
        box_api.items[PLAN]["parent"] = "gone"
        box_api.fail("GET", f"/2.0/files/{PLAN}", status, times=10_000, code=code)

        await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        assert [u for u in EVERYONE if PLAN in db.readable(mail(u))] == []

    async def test_a_hidden_collaborator_list_costs_one_more_read_a_minute(
        self, box_api, db, checkpoints, governor_clock,
    ) -> None:
        """A share that hides its collaborators refuses the list of each of its 40 files. Nobody is shut out for it."""
        company(box_api, db)
        for n in range(40):
            box_api.add_file(f"41{n:02}", f"file-{n}.pdf", ANN, parent=DOCS)
        connector = await ready_connector(db, checkpoints)
        for item in box_api.items.values():
            box_api.fail("GET", f"/2.0/{item['type']}s/{item['id']}/collaborations", 403, times=10_000, code=AMBIGUOUS)
        before, started = len(box_api.requests), governor_clock.now

        await connector.run_sync()

        lists = [p for p in content_reads(box_api, before) if p.endswith("/collaborations")]
        controls = [r for r in box_api.requests[before:] if r.path == "/2.0/folders/0" and r.query.get("fields") == "id"]
        minutes = (governor_clock.now - started) // 60 + 1
        assert len(lists) > 40 and len(controls) <= len(EVERYONE) * minutes
        assert connector._refused_ids == frozenset() and connector._read_complete


class TestAFolderBoxWouldNotList:
    """A folder just shown in the one above it, whose own listing Box then refuses."""

    @staticmethod
    def files(db: FakeBoxRecordsDb) -> set[str]:
        return {i for i in db.records if db.live(i) and i.startswith("2")}

    @pytest.mark.parametrize("folder", [OLD, DOCS, FINANCE], ids=["inside another", "at the top", "another at the top"])
    @pytest.mark.parametrize("status,code", [(403, "forbidden_by_policy"), (403, AMBIGUOUS), (404, "not_found")])
    async def test_refused_once_in_the_first_sync_it_is_read_by_the_next_run(
        self, box_api, db, checkpoints, caplog, folder, status, code,
    ) -> None:
        company(box_api, db)
        connector = await ready_connector(db, checkpoints)
        box_api.fail("GET", f"/2.0/folders/{folder}/items", status, times=len(EVERYONE), code=code)
        with caplog.at_level(logging.WARNING):
            await platform_full_sync(connector, checkpoints, db)
        assert differences(box_api, db, EVERYONE), "the folder was read all the same"
        assert [r.folder_id for r in caplog.records if r.getMessage() == "box.walk.listing_refused"] == [folder]
        assert checkpoints.cursor() is not None, "one folder does not keep the walk owed"

        box_api.faults.clear()
        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and stored_as_in_box(box_api, db) == {}
        assert marks(checkpoints) == {}

    @pytest.mark.parametrize("status,code", [(403, "insufficient_scope"), (403, AMBIGUOUS), (404, "not_found")])
    async def test_a_second_page_refused_is_read_by_the_next_run(self, box_api, db, checkpoints, status, code) -> None:
        company(box_api, db)
        for n in range(4):
            box_api.add_file(f"42{n:02}", f"file-{n}.pdf", ANN, parent=FINANCE)
        box_api.page_cap[f"/2.0/folders/{FINANCE}/items"] = 2
        connector = await ready_connector(db, checkpoints)
        box_api.fail("GET", f"/2.0/folders/{FINANCE}/items", status, times=1000, code=code, query={"marker": "2"})
        await run_may_fail(platform_full_sync(connector, checkpoints, db))
        assert differences(box_api, db, [ANN, CID]) != {}

        box_api.faults.clear()
        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    async def test_a_new_folder_whose_listing_is_refused_once_is_read_by_the_next_run(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        new_folder(box_api)
        box_api.fail("GET", "/2.0/folders/1101/items", 404, times=1, code="not_found")
        await connector.run_sync()
        assert "1101" in db.records and "2102" not in db.records

        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    async def test_a_folder_closed_for_good_is_told_once_and_asked_less_and_less(self, box_api, db, checkpoints) -> None:
        """A policy closes Old to its owner. No run walks for it, no owner walk is owed for it, and the rest goes on."""
        company(box_api, db)
        connector = await ready_connector(db, checkpoints)
        publish = with_broker(connector)
        box_api.fail("GET", f"/2.0/folders/{OLD}/items", 403, times=10_000, code="forbidden_by_policy")
        await platform_full_sync(connector, checkpoints, db)
        before = len(box_api.requests)
        for _ in range(24 * 30):
            await connector.run_sync()

        mark = marks(checkpoints)[f"item:{OLD}"]
        assert list(marks(checkpoints)) == [f"item:{OLD}"] and mark["event_type"] == LISTING_REFUSED
        tries = len([r for r in box_api.requests[before:] if r.path == f"/2.0/folders/{OLD}/items"])
        assert MAX_MARK_ATTEMPTS < tries < 40 and mark["attempts"] == tries
        assert [r for r in box_api.requests[before:] if r.path == "/2.0/folders/0/items"] == [], "no walk"
        [message] = [m for m in await told(connector, publish) if "could not be read back" in m]
        assert "@" not in message
        box_api.faults.clear()
        for _ in range(33):
            await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}


class TestARemovalOfWhichPartNeverComes:
    """What a change took away is gone with the first run that reads the item. What may still be missing (what a folder holds that
    is closed to the app, the grant of a group Box does not show) only adds, and is asked for less and less."""

    @staticmethod
    def close(api: FakeBoxApi, folder: str) -> None:
        """A company policy closes a folder: Box shows it to the app and does not list it, whoever the app acts as."""
        api.fail("GET", f"/2.0/folders/{folder}/items", 403, times=10_000, code="forbidden_by_policy")

    @staticmethod
    async def a_week(connector: BoxConnector, api: FakeBoxApi, path: str) -> int:
        """How often a week of hourly runs reads this path."""
        before = len(api.requests)
        for _ in range(24 * 7):
            await run_may_fail(connector.run_sync())
        return len([r for r in api.requests[before:] if r.path == path])

    @pytest.mark.parametrize("event", ["it moves", "it moves to another owner", "a share on it ends", "its link changes"])
    async def test_a_change_of_a_closed_folder_is_applied_and_not_read_in_every_run(self, box_api, db, checkpoints, event) -> None:
        company(box_api, db)
        box_api.collaborate(OLD, CID)
        self.close(box_api, OLD)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        if event.startswith("it moves"):
            move(box_api, OLD, "0" if event == "it moves" else DANS)
        elif event == "a share on it ends":
            box_api.add_user("x-pat", "pat@partner.test", "Pat")
            box_api.external_users.add("x-pat")
            for user in (CID, "x-pat"):                                             # the graph does not know the second
                unshare(box_api, OLD, user)
                tell_share(box_api, "COLLABORATION_REMOVE", OLD, user)
        else:
            tell(box_api, "ITEM_SHARED_UPDATE", OLD)

        await connector.run_sync()

        assert (OLD in db.readable(mail(BOB))) is not event.startswith("it moves")
        assert (OLD in db.readable(mail(CID))) is (event != "a share on it ends")
        mark = marks(checkpoints)[f"item:{OLD}"]                                    # only its listing is owed now
        assert mark["restore"] and not (mark["narrowing"] or mark["moved"] or mark["regroup"] or mark["revocations"])
        assert 0 < await self.a_week(connector, box_api, f"/2.0/folders/{OLD}/items") < 20
        move(box_api, OLD, FINANCE)                                                 # one more change, long after
        await connector.run_sync()
        assert OLD not in db.readable(mail(BOB)) and OLD in db.readable(mail(CID))
        box_api.faults.clear()
        for _ in range(33):
            await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    @pytest.mark.parametrize("closed", [OLD, "1101"], ids=["the folder", "a folder in it"])
    async def test_a_closed_folder_goes_to_another_owner_with_what_is_stored_in_it(self, box_api, db, checkpoints, closed) -> None:
        """Old holds kept.pdf and Inner with deep.txt. It is closed after the first sync, or Inner is, and moves from ann's Docs, which
        bob reads, into Dan's, where cid works."""
        company(box_api, db)
        box_api.add_folder("1101", "Inner", ANN, parent=OLD)
        box_api.add_file("2101", "deep.txt", ANN, parent="1101")
        box_api.collaborate(DANS, CID)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        self.close(box_api, closed)
        move(box_api, OLD, DANS)

        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and [o.source_id for o in db.records["2101"].owners] == [DAN]
        assert 0 < await self.a_week(connector, box_api, f"/2.0/folders/{closed}/items") < 20
        box_api.add_file("2102", "new.txt", DAN, parent=closed)                      # nothing tells the connector
        box_api.faults.clear()
        for _ in range(33):
            await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    async def test_a_listing_that_fails_for_now_hands_nothing_over(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        box_api.fail("GET", f"/2.0/folders/{OLD}/items", 503, times=1000)
        move(box_api, OLD, DANS)
        for _ in range(MAX_MARK_ATTEMPTS + 2):
            await run_may_fail(connector.run_sync())
        assert marks(checkpoints)[f"item:{OLD}"]["narrowing"] is True and {OLD, KEPT} <= db.readable(mail(BOB))
        box_api.faults.clear()

        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {}

    @pytest.mark.parametrize("event", ["its share ends", "its role changes"])
    @pytest.mark.parametrize(("item", "path"), [(TEAM, f"/2.0/folders/{TEAM}"), (NOTES, f"/2.0/files/{NOTES}")], ids=["a folder", "a file"])
    async def test_a_change_for_a_group_box_does_not_show_is_not_read_in_every_run(
        self, box_api, db, checkpoints, item, path, event,
    ) -> None:
        """The app may not read groups. Team, or notes.txt, is shared with one."""
        company(box_api, db)
        if item == NOTES:
            box_api.collaborate(NOTES, "g-team", kind="group")
        for groups in ("/2.0/groups", "/2.0/groups/g-team/memberships"):
            box_api.fail("GET", groups, 403, times=10_000, code="insufficient_scope")
        connector = await ready_connector(db, checkpoints)
        await run_may_fail(platform_full_sync(connector, checkpoints, db))
        if event == "its share ends":
            unshare(box_api, item, "g-team")
            tell_share(box_api, "COLLABORATION_REMOVE", item, "g-team")
        else:
            box_api.collaborations[item][0]["role"] = "editor"
            tell_share(box_api, "COLLABORATION_ROLE_CHANGE", item, "g-team", role="Editor")

        assert 0 < await self.a_week(connector, box_api, path) < 20

    async def test_without_a_licence_the_removal_stays_owed(self, box_api, db, checkpoints) -> None:
        """No grant is written then, so bob keeps his on Docs, which is closed to the app, until there is a licence again."""
        company(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        self.close(box_api, DOCS)
        db.skips_permission_writes = AsyncMock(return_value=True)
        unshare(box_api, DOCS, BOB)
        tell_share(box_api, "COLLABORATION_REMOVE", DOCS, BOB)
        for _ in range(2):
            await connector.run_sync()
        assert marks(checkpoints)[f"item:{DOCS}"]["revocations"] and DOCS in db.readable(mail(BOB))
        db.skips_permission_writes = AsyncMock(return_value=False)

        await connector.run_sync()

        assert DOCS not in db.readable(mail(BOB))

    @pytest.mark.parametrize("after", [0, 2], ids=["from the start", "from the third try on"])
    @pytest.mark.parametrize("trouble", ["Box fails", "the graph fails", "the graph does not say who reads it"])
    @pytest.mark.parametrize("change", ["a file moved", "a share ended"])
    async def test_a_removal_does_not_wait_for_a_refused_owner_when_the_trouble_was_another(
        self, box_api, db, checkpoints, change, trouble, after,
    ) -> None:
        """own.txt moves from Dan's, which bob reads, into ann's Finance, which cid reads; or bob's share on Finance ends with
        dan's, and Box logs only that. Box refuses ann. For some hours Box fails when asked as cid, or the graph does. Then what
        cid reads tells that bob has lost it, though ann is still refused, and a change of ann's own was tried before in that run."""
        holders = "get_users_with_permission_to_node"
        company(box_api, db)
        item, path = (OWN, f"/2.0/files/{OWN}") if change == "a file moved" else (FINANCE, f"/2.0/folders/{FINANCE}")
        for user in (BOB, DAN):
            box_api.collaborate(FINANCE if change == "a share ended" else DANS if user == BOB else BOBS, user)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert item in db.readable(mail(BOB))
        refuse_account(box_api, ANN, "terms to accept")
        box_api.fail("GET", path, 404, times=after, as_user=CID)                    # not yet
        if trouble == "the graph fails":
            db.fail_write_for.add(item)
        elif trouble == "the graph does not say who reads it":
            db.failing.add(holders)
        else:
            box_api.fail("GET", path, 503, times=1000, as_user=CID)
        move(box_api, DOCS, TEAM)
        if change == "a file moved":
            move(box_api, OWN, FINANCE, told=False)
            tell(box_api, "MOVE", OWN, by=CID)
        else:
            for user in (BOB, DAN):
                unshare(box_api, FINANCE, user)
            tell_share(box_api, "COLLABORATION_REMOVE", FINANCE, DAN)
        for _ in range(MAX_MARK_ATTEMPTS + 3):
            await run_may_fail(connector.run_sync())
        assert marks(checkpoints)[f"item:{item}"]["attempts"] >= MAX_MARK_ATTEMPTS
        box_api.faults.clear()
        db.fail_write_for.clear()
        db.failing.discard(holders)

        await connector.run_sync()

        assert item not in db.readable(mail(BOB))


class TestAWalkThatHasToResume:
    async def test_it_goes_on_where_it_stopped_though_every_top_folder_holds_a_closed_one(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """A policy closes one folder in each of ann's 8 top folders, and the process is restarted after every third of them.
        Each start goes on behind the last one, and no closed folder is forgotten, whichever start met it."""
        class Restarted(BaseException):
            """Nothing of the run goes on after it."""

        monkeypatch.setattr(box_connector, "CHECKPOINT_EVERY", 1)
        add(box_api, db, ANN)
        closed = [f"19{n:02}" for n in range(8)]
        for n, folder in enumerate(closed):
            box_api.add_folder(f"18{n:02}", f"Top {n}", ANN)
            box_api.add_folder(folder, "Closed", ANN, parent=f"18{n:02}")
            box_api.add_file(f"29{n:02}", f"{n}.txt", ANN, parent=folder)
            box_api.fail("GET", f"/2.0/folders/{folder}/items", 403, times=1000, code="forbidden_by_policy")
        walk_root, begun = BoxWalk._walk_root, []

        async def restarted_after_three(walk: BoxWalk, root: Any) -> None:  # noqa: ANN401
            if root.item_id not in walk.completed_before:
                if len(begun) == 3:
                    raise Restarted
                begun.append(root.item_id)
            await walk_root(walk, root)

        monkeypatch.setattr(BoxWalk, "_walk_root", restarted_after_three)
        starts = 0
        while checkpoints.cursor() is None and starts < 5:
            starts, begun[:] = starts + 1, []
            with suppress(Restarted):
                await run_may_fail((await ready_connector(db, checkpoints)).run_sync())

        assert starts == 3
        assert {m["id"] for m in marks(checkpoints).values() if m["event_type"] == LISTING_REFUSED} == set(closed)
        box_api.faults.clear()
        connector = await ready_connector(db, checkpoints)
        for _ in range(3):
            await connector.run_sync()
        assert differences(box_api, db, [ANN]) == {} and marks(checkpoints) == {}


    async def test_the_closed_folders_stay_in_the_checkpoint_until_their_marks_are_kept(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """Our store refuses the pending changes just as the walk ends. What the closed folder holds still arrives once Box lists it."""
        add(box_api, db, ANN)
        box_api.add_folder("1800", "Top", ANN)
        box_api.add_folder("1900", "Closed", ANN, parent="1800")
        box_api.add_file("2900", "in.txt", ANN, parent="1900")
        box_api.fail("GET", "/2.0/folders/1900/items", 403, times=1000, code="forbidden_by_policy")
        connector = await ready_connector(db, checkpoints)
        write, left = connector.config_service.update_config, [1]

        async def refused_once(path: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if path == MARKS_PATH and left[0]:
                left[0] -= 1
                return False
            return await write(path, *args, **kwargs)

        monkeypatch.setattr(connector.config_service, "update_config", refused_once)
        await run_may_fail(connector.run_sync())
        assert left == [0] and checkpoints.cursor() is None

        await run_may_fail(connector.run_sync())

        assert marks(checkpoints)["item:1900"]["event_type"] == LISTING_REFUSED
        box_api.faults.clear()
        for _ in range(3):
            await connector.run_sync()
        assert differences(box_api, db, [ANN]) == {}


class TestAPartnersFolderBoxWouldNotList:
    """A partner's folder, shared with bob and dan: nobody the app can act as owns what is in it."""

    @staticmethod
    def shared_by_a_partner(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
        """Partner holds Deep, with offer.pdf in it, and terms.txt."""
        company(api, db)
        api.add_user("x-pat", "pat@partner.test", "Pat")
        api.external_users.add("x-pat")
        api.refuse_as_user.add("x-pat")
        api.add_folder("1301", "Partner", "x-pat")
        api.add_folder("1302", "Deep", "x-pat", parent="1301")
        api.add_file("2301", "offer.pdf", "x-pat", parent="1302")
        api.add_file("2302", "terms.txt", "x-pat", parent="1301")
        api.collaborate("1301", BOB)
        api.collaborate("1301", DAN)

    @pytest.mark.parametrize("folder", ["1302", "1301"], ids=["inside the shared one", "the shared one"])
    @pytest.mark.parametrize("status,code", [(403, "forbidden_by_policy"), (403, AMBIGUOUS), (404, "not_found")])
    async def test_refused_once_in_the_first_sync_it_is_read_by_the_next_run(
        self, box_api, db, checkpoints, folder, status, code,
    ) -> None:
        self.shared_by_a_partner(box_api, db)
        connector = await ready_connector(db, checkpoints)
        box_api.fail("GET", f"/2.0/folders/{folder}/items", status, times=2, code=code)   # bob's ask, and dan's
        await platform_full_sync(connector, checkpoints, db)
        assert "2301" not in db.records and checkpoints.cursor() is not None

        box_api.faults.clear()
        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and stored_as_in_box(box_api, db) == {}
        assert marks(checkpoints) == {}

    async def test_closed_for_good_a_change_of_it_is_applied_and_not_read_in_every_run(self, box_api, db, checkpoints) -> None:
        """cid's share on Deep ends. bob and dan still see it, and Box lists it to neither."""
        never = TestARemovalOfWhichPartNeverComes
        self.shared_by_a_partner(box_api, db)
        box_api.collaborate("1302", CID)
        never.close(box_api, "1302")
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        unshare(box_api, "1302", CID)
        tell_share(box_api, "COLLABORATION_REMOVE", "1302", CID)

        await connector.run_sync()

        assert "1302" not in db.readable(mail(CID)) and "1302" in db.readable(mail(BOB)) & db.readable(mail(DAN))
        assert 0 < await never.a_week(connector, box_api, "/2.0/folders/1302/items") < 40      # each try asks both

    @pytest.mark.parametrize("files", ["still open", "closed too"])
    async def test_closed_for_good_it_neither_fails_a_full_sync_nor_stops_its_clean_up(self, box_api, db, checkpoints, files) -> None:
        """A policy at the partner's closes Deep to both. Before, each run walked the whole share again, no full sync was
        ever complete, and nothing Box took away elsewhere was taken away here. Who opens offer.pdf in it keeps it; what Box keeps
        from the app file by file goes, as anywhere."""
        self.shared_by_a_partner(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert "2301" in db.readable(mail(BOB)) & db.readable(mail(DAN))
        box_api.fail("GET", "/2.0/folders/1302/items", 403, times=100_000, code="forbidden_by_policy")
        if files == "closed too":
            box_api.fail("GET", "/2.0/files/2301", 403, times=100_000, code="forbidden_by_policy")
        unshare(box_api, DOCS, BOB)

        await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True and connector._run_failures == {}
        assert PLAN not in db.readable(mail(BOB)) and "2302" in db.readable(mail(BOB))
        assert [("2301" in db.readable(mail(reader))) for reader in (BOB, DAN)] == [files == "still open"] * 2
        before = len(box_api.requests)
        for _ in range(24 * 7):
            await connector.run_sync()
        assert [r for r in box_api.requests[before:] if r.path in ("/2.0/folders/0/items", "/2.0/folders/1301/items")] == []
        assert len([r for r in box_api.requests[before:] if r.path == "/2.0/folders/1302/items"]) < 20, "asked less and less"
        box_api.faults.clear()
        for _ in range(33):
            await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    @pytest.mark.parametrize("owner,closed", [
        *((owner, "1302") for owner in ("a partner", "someone who left", "someone Box refuses", "not in PipesHub", "in PipesHub")),
        *((owner, "1301") for owner in ("a partner", "someone who left", "someone Box refuses", "not in PipesHub", "in PipesHub")),
    ])
    async def test_a_full_sync_keeps_what_people_still_open_in_a_closed_folder(self, box_api, db, checkpoints, owner, closed) -> None:
        """bob reads Shared, and cid through a group. A policy closes Deep, in it, or Shared itself. Box still answers for each file.
        gone.txt, in Deep, is deleted, and terms.txt has left for the top of its owner's files, both unseen."""
        company(box_api, db)
        box_api.reports_has_collaborations = False
        who = "x-own"
        box_api.add_user(who, mail(who), "Own")
        if owner == "a partner":
            box_api.external_users.add(who)
            box_api.refuse_as_user.add(who)
        elif owner == "in PipesHub":
            db.active_emails.add(mail(who))
        box_api.add_folder("1301", "Shared", who)
        box_api.add_folder("1302", "Deep", who, parent="1301")
        box_api.add_folder("1303", "Deeper", who, parent="1302")
        for file, name, parent in (("2301", "offer.pdf", "1302"), ("2302", "terms.txt", "1302"), ("2303", "gone.txt", "1302"), ("2304", "deep.txt", "1303")):
            box_api.add_file(file, name, who, parent=parent)
        box_api.collaborate("1301", BOB)
        box_api.collaborate("1301", "g-team", kind="group")
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        if owner == "someone who left":
            box_api.set_status(who, "inactive", keep_available=True)
            await connector.run_sync()
        elif owner == "someone Box refuses":
            box_api.refuse_as_user.add(who)
        TestARemovalOfWhichPartNeverComes.close(box_api, closed)
        box_api.trash("2303")
        box_api.items["2302"]["parent"] = "0"

        for _ in range(2):
            await platform_full_sync(connector, checkpoints, db)
            assert connector.full_sync_coverage().complete
            assert differences(box_api, db, EVERYONE) == {}
            await connector.run_sync()
            assert differences(box_api, db, EVERYONE) == {}

    @pytest.mark.parametrize("goes", ["up.txt", "Kit, with kit.txt in it", "in.txt, whose folder goes the other way", "bob's own notes.txt",
                                      "also.txt, out of what else its owner shares", "also.txt, which nobody but ann read"])
    @pytest.mark.parametrize("owner", ["a partner", "someone who left", "someone Box refuses", "in PipesHub"])
    async def test_what_goes_from_an_open_folder_into_a_closed_one_keeps_its_readers(self, box_api, db, checkpoints, owner, goes) -> None:
        """bob reads Shared, and cid through a group. In the hour before a full sync, something in Open, in it, goes into Deep, in it too,
        which is closed; or bob puts a file there, his own or one of Also, which ann reads too; or the owner puts one of Also there,
        and ann alone read that. Nobody can list Deep, and who reads Shared still opens what is in it."""
        company(box_api, db)
        who = "x-own"
        box_api.add_user(who, mail(who), "Own")
        if owner == "a partner":
            box_api.external_users.add(who)
            box_api.refuse_as_user.add(who)
        elif owner == "in PipesHub":
            db.active_emails.add(mail(who))
        for folder, name, above in (("1201", "Also", "0"), ("1301", "Shared", "0"), ("1302", "Deep", "1301"), ("1303", "Open", "1301"),
                                    ("1304", "Kit", "1303"), ("1305", "Inner", "1302")):
            box_api.add_folder(folder, name, who, parent=above)
        for file, name, above in (("2301", "up.txt", "1303"), ("2302", "kit.txt", "1304"), ("2303", "in.txt", "1305"), ("2304", "gone.txt", "1303"),
                                  ("2201", "also.txt", "1201")):
            box_api.add_file(file, name, who, parent=above)
        for reader in (ANN,) if goes.endswith("nobody but ann read") else (ANN, BOB):
            box_api.collaborate("1201", reader, role="editor")
        box_api.collaborate("1301", BOB, role="editor")
        box_api.collaborate("1301", "g-team", kind="group")
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        if owner == "someone who left":
            box_api.set_status(who, "inactive", keep_available=True)
            await connector.run_sync()
        elif owner == "someone Box refuses":
            box_api.refuse_as_user.add(who)
        TestARemovalOfWhichPartNeverComes.close(box_api, "1302")
        if goes == "up.txt":
            box_api.items["2301"]["parent"] = "1302"
        elif goes.startswith("Kit"):
            box_api.items["1304"]["parent"] = "1302"
        elif goes.startswith("in.txt"):
            # Stored under Inner, which the walk finds in Open now.
            box_api.items["2303"]["parent"], box_api.items["1305"]["parent"] = "1302", "1303"
        elif goes.startswith("also.txt"):
            box_api.items["2201"]["parent"] = "1302"
        else:
            box_api.items[NOTES]["parent"], box_api.items[NOTES]["owner"] = "1302", who
        box_api.trash("2304")
        before = len(box_api.requests)

        for _ in range(2):
            await platform_full_sync(connector, checkpoints, db)
            # What was deleted while Box refuses its owner is kept, for the owner alone.
            assert connector.full_sync_coverage().complete and db.live("2304") is (owner == "someone Box refuses")
            assert differences(box_api, db, EVERYONE) == {}
            await connector.run_sync()
            assert differences(box_api, db, EVERYONE) == {}
        asked = [r for r in box_api.requests[before:] if r.path == "/2.0/files/2304"]
        assert len(asked) <= (2 if owner == "someone Box refuses" else 1), "once a full sync, as long as it is stored"

    @pytest.mark.parametrize("closed", [0, 1, 4])
    async def test_a_share_is_read_once_and_each_file_in_it_asked_about_once(self, box_api, db, checkpoints, monkeypatch, closed) -> None:
        """A partner shares a folder with bob, with six parts in it, and a file by itself. Some of the parts are closed. The first part is
        shared with ann too, by itself."""
        self.shared_by_a_partner(box_api, db)
        parts = [f"14{n:02d}" for n in range(6)]
        for part in parts:
            box_api.add_folder(part, f"Part {part}", "x-pat", parent="1301")
            box_api.add_folder(f"9{part}", "In it", "x-pat", parent=part)
            box_api.add_file(f"8{part}", f"{part}.txt", "x-pat", parent=f"9{part}")
        box_api.collaborate(parts[0], ANN)
        box_api.add_file("2400", "alone.txt", "x-pat")
        box_api.collaborate("2400", BOB)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        for part in parts[:closed]:
            TestARemovalOfWhichPartNeverComes.close(box_api, part)
        look, looked = db.get_records_by_parent, []

        async def counted(connector_id: str, parent_external_record_id: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            looked.append(parent_external_record_id)
            return await look(connector_id, parent_external_record_id, *args, **kwargs)

        monkeypatch.setattr(db, "get_records_by_parent", counted)
        before = len(box_api.requests)

        await platform_full_sync(connector, checkpoints, db)

        bobs, anns = ["1301", "1302", *parts, *(f"9{part}" for part in parts)], [parts[0], f"9{parts[0]}"]
        assert sorted(looked) == (sorted(bobs + anns) if closed else [])
        asked = [r.path for r in box_api.requests[before:] if r.path.startswith("/2.0/files/8") and not r.path.endswith("/collaborations")]
        assert sorted(asked) == [f"/2.0/files/8{part}" for part in parts[:closed]]
        assert differences(box_api, db, EVERYONE) == {}

    async def test_a_partners_file_shared_so_that_no_list_shows_it_stays_through_a_full_sync(self, box_api, db, checkpoints) -> None:
        """bob worked on alone.txt, a partner's, and shared it with dan, who does not find it among his files. The partner has taken bob off
        it since, and Box does not log that. The app reads it as dan alone, and it is stored in nobody's drive."""
        self.shared_by_a_partner(box_api, db)
        box_api.add_file("2400", "alone.txt", "x-pat")
        box_api.collaborate("2400", BOB, role="editor")
        box_api.collaborate("2400", DAN, access_only=True)
        tell_share(box_api, "COLLABORATION_ACCEPT", "2400", DAN)
        box_api.events[-1]["created_by"] = mini(box_api, BOB)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert differences(box_api, db, EVERYONE) == {}
        box_api.collaborations["2400"] = [c for c in box_api.collaborations["2400"] if c["accessible_by"]["id"] != BOB]

        for _ in range(2):
            await platform_full_sync(connector, checkpoints, db)
            assert connector.full_sync_coverage().complete and "2400" in db.readable(mail(DAN))
            await connector.run_sync()
            assert differences(box_api, db, EVERYONE) == {}

    @pytest.mark.parametrize("closed", ["nothing", "Docs"])
    async def test_who_reads_a_refused_owners_folder_by_a_share_no_list_shows_keeps_what_is_in_it(self, box_api, db, checkpoints, closed) -> None:
        """dan opens ann's Docs by a share that is not among his files, and Box refuses ann."""
        company(box_api, db)
        box_api.collaborate(DOCS, DAN, access_only=True)
        tell_share(box_api, "COLLABORATION_ACCEPT", DOCS, DAN)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert {PLAN, OLD, KEPT} <= db.readable(mail(DAN))
        box_api.collaborations[DOCS] = [c for c in box_api.collaborations[DOCS] if c["accessible_by"]["id"] == DAN]
        if closed == "Docs":
            TestARemovalOfWhichPartNeverComes.close(box_api, DOCS)
        box_api.refuse_as_user.add(ANN)

        await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete and {PLAN, OLD, KEPT} <= db.readable(mail(DAN))
        assert differences(box_api, db, [BOB, CID, DAN]) == {}

    @pytest.mark.parametrize("sync", ["a full sync", "a run that lists again"])
    async def test_a_shared_folder_closed_while_its_owner_is_refused_keeps_its_readers(self, box_api, db, checkpoints, sync) -> None:
        """ann's Docs, which bob reads, with plan.pdf and Old in it, is closed, and Box refuses ann for days. What it holds is asked about
        once, and its listing a few times. Then ann is let in, and Docs opens, with new.txt in it."""
        company(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        TestARemovalOfWhichPartNeverComes.close(box_api, DOCS)
        box_api.refuse_as_user.add(ANN)
        await connector.run_sync()
        box_api.add_file("2099", "new.txt", ANN, parent=DOCS)

        if sync == "a full sync":
            await platform_full_sync(connector, checkpoints, db)
            assert connector.full_sync_coverage().complete
        else:
            checkpoints.sync_points.clear()
            await connector.run_sync()

        others = [BOB, CID, DAN]
        assert {PLAN, OLD, KEPT} <= db.readable(mail(BOB)) and differences(box_api, db, others) == {BOB: {"extra": set(), "missing": {"2099"}}}
        before = len(box_api.requests)
        for _ in range(30):
            await connector.run_sync()
        asked = [r.path for r in box_api.requests[before:] if DOCS in r.path or "/files/20" in r.path]
        assert asked.count(f"/2.0/folders/{DOCS}/items") == MAX_MARK_ATTEMPTS and not [p for p in asked if "/files/" in p]
        assert differences(box_api, db, others) == {BOB: {"extra": set(), "missing": {"2099"}}}
        box_api.refuse_as_user.clear()
        for _ in range(3):
            await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {who: {"extra": set(), "missing": {"2099"}} for who in (ANN, BOB)}
        box_api.faults.clear()
        for _ in range(33):
            await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    async def test_a_walk_that_goes_on_once_its_folder_opens_does_not_read_it_twice(self, box_api, db, checkpoints, monkeypatch) -> None:
        """The same, and the process is killed later in that walk. The next one goes on with it: ann is let in, Docs is open and is read,
        and it is owed nothing more."""
        monkeypatch.setattr(box_connector, "CHECKPOINT_EVERY", 1)
        company(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        TestARemovalOfWhichPartNeverComes.close(box_api, DOCS)
        box_api.refuse_as_user.add(ANN)
        checkpoints.sync_points.clear()

        def killed() -> None:
            raise asyncio.CancelledError

        box_api.flip(f"/2.0/folders/{TEAM}/items", CID, killed)
        with pytest.raises(asyncio.CancelledError):
            await connector.run_sync()
        assert DOCS in checkpoints.kv[f"/services/connectors/{CONNECTOR_ID}/box/walk"]["refused"], "kept with the walk"
        box_api.faults.clear()
        box_api.refuse_as_user.clear()
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {}
        assert [m for m in marks(checkpoints).values() if m["event_type"] == LISTING_REFUSED] == []

    @pytest.mark.parametrize("closed", ["1302", "1303", "1304"])
    @pytest.mark.parametrize("at", ["1301", "1302", "1303"])
    async def test_an_owner_refused_half_way_through_his_shared_folder_costs_its_readers_nothing(
        self, box_api, db, checkpoints, at, closed,
    ) -> None:
        """Box refuses the owner of Shared as a full sync lists it, or a folder in it, as him. One folder in it is closed to the app. bob
        and cid keep the others, and what they still open in that one, and find what came into the others since."""
        company(box_api, db)
        who = "x-own"
        box_api.add_user(who, mail(who), "Own")
        db.active_emails.add(mail(who))
        for folder, name, above in (("1301", "Shared", "0"), ("1302", "A", "1301"), ("1303", "B", "1301"), ("1304", "C", "1301")):
            box_api.add_folder(folder, name, who, parent=above)
            box_api.add_file(f"2{folder[1:]}", f"{name}.txt", who, parent=folder)
        box_api.collaborate("1301", BOB)
        box_api.collaborate("1301", "g-team", kind="group")
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        TestARemovalOfWhichPartNeverComes.close(box_api, closed)
        for folder in {"1302", "1303", "1304"} - {closed}:
            box_api.add_file(f"3{folder[1:]}", "since.txt", who, parent=folder)
        box_api.flip(f"/2.0/folders/{at}/items", who, lambda: box_api.refuse_as_user.add(who))

        await platform_full_sync(connector, checkpoints, db)

        assert who in box_api.refuse_as_user and connector.full_sync_coverage().complete
        assert differences(box_api, db, EVERYONE) == {}

    async def test_an_account_refused_half_way_through_what_it_alone_sees_is_owed_one_read_and_not_one_for_each_folder(
        self, box_api, db, checkpoints,
    ) -> None:
        """Box refuses ann as a full sync lists the first of three folders in one of hers that nobody else sees."""
        company(box_api, db)
        for folder, name, above in (("1301", "Own", "0"), ("1302", "A", "1301"), ("1303", "B", "1301"), ("1304", "C", "1301")):
            box_api.add_folder(folder, name, ANN, parent=above)
            box_api.add_file(f"2{folder[1:]}", f"{name}.txt", ANN, parent=folder)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        box_api.flip("/2.0/folders/1302/items", ANN, lambda: box_api.refuse_as_user.add(ANN))

        await platform_full_sync(connector, checkpoints, db)

        assert ANN in box_api.refuse_as_user and differences(box_api, db, EVERYONE) == {}
        assert list(marks(checkpoints)) == [f"{OWNER_WALK}:{ANN}"]

    @pytest.mark.parametrize("inner", ["is deleted", "stays, and dan has a share on it"])
    @pytest.mark.parametrize("goes,parent", [
        ("up into Deep", "1302"), ("into Other", "1304"), ("into New, made since", "1305"), ("into Far, closed too", "1306"),
        ("into Back, restored since", "1307"),
    ], ids=lambda v: "" if v.isdigit() else v)
    @pytest.mark.parametrize("owner", ["a partner", "a partner who shares Deep alone", "someone who left", "someone Box refuses", "in PipesHub"])
    async def test_what_moves_inside_a_closed_folder_is_where_its_readers_see_it(
        self, box_api, db, checkpoints, owner, goes, parent, inner,
    ) -> None:
        """bob reads Shared, and cid through a group. Deep, in it, is closed, and up.txt leaves Inner, in Deep, in the hour before a full
        sync. It goes where bob sees it: into the nearest folder above it that is stored, and that no full sync has unlinked. Who has a
        share on Deep alone sees the path from there on."""
        company(box_api, db)
        box_api.reports_has_collaborations = False
        who = "x-own"
        box_api.add_user(who, mail(who), "Own")
        if owner.startswith("a partner"):
            box_api.external_users.add(who)
            box_api.refuse_as_user.add(who)
        elif owner == "in PipesHub":
            db.active_emails.add(mail(who))
        for folder, name, above in (("1301", "Shared", "0"), ("1302", "Deep", "1301"), ("1303", "Inner", "1302"), ("1304", "Other", "1302"),
                                    ("1306", "Far", "1301"), ("1307", "Back", "1302")):
            box_api.add_folder(folder, name, who, parent=above)
        box_api.add_file("2301", "up.txt", who, parent="1303")
        shared = "1302" if owner.endswith("alone") else "1301"
        box_api.collaborate(shared, BOB)
        box_api.collaborate(shared, "g-team", kind="group")
        if inner.startswith("stays"):
            box_api.collaborate("1303", DAN, access_only=True)
        box_api.collaborate("1304", ANN, access_only=True)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        if parent == "1307":
            box_api.trash("1307")
            await platform_full_sync(connector, checkpoints, db)
            assert "1307" in db.records and not db.live("1307")
            box_api.items["1307"] = box_api.trash_bin.pop("1307")
        if owner == "someone who left":
            box_api.set_status(who, "inactive", keep_available=True)
            await connector.run_sync()
        elif owner == "someone Box refuses":
            box_api.refuse_as_user.add(who)
        for folder in ("1302", "1306"):
            TestARemovalOfWhichPartNeverComes.close(box_api, folder)
        if parent == "1305":
            box_api.add_folder("1305", "New", who, parent="1302")
        box_api.items["2301"]["parent"] = parent
        if inner == "is deleted":
            box_api.trash("1303")

        for _ in range(2):
            await platform_full_sync(connector, checkpoints, db)
            assert connector.full_sync_coverage().complete
            for _ in range(2):
                readers = set() if (shared, parent) == ("1302", "1306") else {BOB, CID} | ({ANN} if parent == "1304" else set())
                assert {u for u in EVERYONE if "2301" in db.readable(mail(u))} == readers
                assert not any(wrong["extra"] for wrong in differences(box_api, db, EVERYONE).values())
                await connector.run_sync()

    @pytest.mark.parametrize("owner", ["a partner", "in PipesHub"])
    async def test_what_it_holds_is_asked_about_once_a_full_sync(self, box_api, db, checkpoints, owner) -> None:
        self.shared_by_a_partner(box_api, db)
        if owner == "in PipesHub":
            box_api.external_users.clear()
            box_api.refuse_as_user.clear()
            db.active_emails.add("pat@partner.test")
        for n in range(20):
            box_api.add_file(f"24{n:02d}", f"{n}.txt", "x-pat", parent="1302")
        box_api.add_file("2500", "gone.txt", "x-pat", parent="1302")
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        TestARemovalOfWhichPartNeverComes.close(box_api, "1302")
        box_api.trash("2500")
        await platform_full_sync(connector, checkpoints, db)
        assert not db.live("2500") and differences(box_api, db, EVERYONE) == {}
        checkpoints.graph_provider.asked_links.clear()
        before = len(box_api.requests)

        await platform_full_sync(connector, checkpoints, db)

        assert differences(box_api, db, EVERYONE) == {}
        assert [r for r in box_api.requests[before:] if r.path.startswith("/2.0/files/2500")] == [], "it is gone already"
        asked = [r for r in box_api.requests[before:] if r.path.startswith(("/2.0/files/2301", "/2.0/files/24"))]
        assert len(asked) == 2 * 21, "each file, and who works in it"
        assert owner == "a partner" or {r.as_user for r in asked} == {"x-pat"}, "its owner, who sees all of it"
        assert checkpoints.graph_provider.asked_links == ([22, 1] if owner == "a partner" else [1]), "all of them at once, and Deep's own mark"

    async def test_a_graph_that_cannot_say_what_it_holds_ends_the_full_sync_with_nothing_unlinked(self, box_api, db, checkpoints) -> None:
        """Deep is closed, and the graph fails as the full sync looks up what is stored in the share it is in."""
        self.shared_by_a_partner(box_api, db)
        box_api.external_users.clear()
        box_api.refuse_as_user.clear()
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        box_api.refuse_as_user.add("x-pat")
        TestARemovalOfWhichPartNeverComes.close(box_api, "1302")
        db.failing.add("get_records_by_parent")

        await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False and "2301" in db.readable(mail(BOB))

    async def test_a_share_whose_first_read_is_cut_short_is_read_by_the_next_run(self, box_api, db, checkpoints) -> None:
        """Partner is shared with cid too, and Box fails the listing of it for that run. By the next one it is stored, and
        cid's root shows nothing new."""
        self.shared_by_a_partner(box_api, db)
        box_api.collaborations["1301"].clear()
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        await connector.run_sync()
        box_api.collaborate("1301", CID)
        tell_share(box_api, "COLLABORATION_INVITE", "1301", CID)
        box_api.fail("GET", "/2.0/folders/1302/items", 503, times=1000)
        await connector.run_sync()
        assert "2302" in db.readable(mail(CID)) and "2301" not in db.records

        box_api.faults.clear()
        for _ in range(2):
            await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}


def refuse_account(api: FakeBoxApi, user: str, how: str) -> None:
    if OF_ONE_ACCOUNT[how] is None:
        api.refuse_as_user.add(user)
    else:
        status, code = OF_ONE_ACCOUNT[how]
        api.refuse_content(code, status, as_user=user)


def allow_account(api: FakeBoxApi, user: str) -> None:
    api.refuse_as_user.discard(user)
    api._content_refused.pop(user, None)


EACH_REFUSAL = pytest.mark.parametrize("how", list(OF_ONE_ACCOUNT))


class TestAnAccountBoxRefuses:
    """dan is an active account Box will not let the app act as. ann, bob and cid have nothing to do with it."""

    @EACH_REFUSAL
    async def test_a_full_sync_still_takes_away_what_others_may_no_longer_see(self, box_api, db, checkpoints, how) -> None:
        connector = await synced(box_api, db, checkpoints)
        refuse_account(box_api, DAN, how)
        unshare(box_api, DOCS, BOB)                                   # no event tells the connector
        box_api.items.pop(BUDGET)

        await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        assert differences(box_api, db, EVERYONE) == {}
        assert OWN in db.readable(mail(DAN)), "dan still reads what is dan's"

    @EACH_REFUSAL
    async def test_the_hourly_runs_after_it_read_only_what_changed(self, box_api, db, checkpoints, how) -> None:
        """Before, one refused account made every run walk all of Box again, and its changes were never applied."""
        connector = await synced(box_api, db, checkpoints)
        refuse_account(box_api, DAN, how)
        await platform_full_sync(connector, checkpoints, db)
        before = len(box_api.requests)
        for n in range(24):
            box_api.add_file(f"51{n:02}", f"file-{n}.pdf", ANN, parent=DOCS)
            tell(box_api, "UPLOAD", f"51{n:02}")
            await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {}
        assert [r for r in box_api.requests[before:] if r.path == "/2.0/folders/0/items" and r.as_user != DAN] == []
        assert len(content_reads(box_api, before, DAN)) <= 8, "asked less and less"

    @EACH_REFUSAL
    @pytest.mark.parametrize("synced_before", [True, False], ids=["synced before", "refused from the first sync"])
    async def test_once_box_allows_it_everything_it_sees_arrives(
        self, box_api, db, checkpoints, how, synced_before,
    ) -> None:
        company(box_api, db)
        connector = await ready_connector(db, checkpoints)
        if synced_before:
            await platform_full_sync(connector, checkpoints, db)
        refuse_account(box_api, DAN, how)
        await platform_full_sync(connector, checkpoints, db)
        # Changes nobody tells the connector of: the full sync that stands in for their events could not read dan's.
        box_api.items[OWN]["name"] = "own-v2.txt"
        box_api.add_file("2201", "new.txt", DAN, parent=DANS)
        await platform_full_sync(connector, checkpoints, db)
        await connector.run_sync()
        assert differences(box_api, db, [ANN, BOB, CID]) == {}
        allow_account(box_api, DAN)

        for _ in range(4):
            await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and stored_as_in_box(box_api, db) == {}
        assert marks(checkpoints) == {}

    @EACH_REFUSAL
    async def test_a_change_of_its_own_content_waits_for_it(self, box_api, db, checkpoints, how) -> None:
        connector = await synced(box_api, db, checkpoints)
        refuse_account(box_api, DAN, how)
        for n in range(3):
            box_api.add_file(f"220{n}", f"new-{n}.txt", DAN, parent=DANS)
            tell(box_api, "UPLOAD", f"220{n}", by=DAN)
        rename(box_api)

        await connector.run_sync()

        assert set(marks(checkpoints)) == {"item:2200", "item:2201", "item:2202"}
        assert differences(box_api, db, [ANN, BOB, CID]) == {} and stored_as_in_box(box_api, db) == {}
        allow_account(box_api, DAN)
        await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    async def test_a_long_refusal_leaves_one_mark_not_one_for_each_change(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        refuse_account(box_api, DAN, "terms to accept")
        most = 0
        for n in range(60):
            box_api.add_file(f"52{n:02}", f"file-{n}.txt", DAN, parent=DANS)
            tell(box_api, "UPLOAD", f"52{n:02}", by=DAN)
            await connector.run_sync()
            most = max(most, len(marks(checkpoints)))

        assert most <= MAX_MARK_ATTEMPTS + 1
        assert marks(checkpoints)[f"{OWNER_WALK}:{DAN}"]["event_type"] == ACCOUNT_REFUSED
        allow_account(box_api, DAN)
        for _ in range(33):
            await connector.run_sync()
        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    @pytest.mark.parametrize(("hours", "by"), [(7, CID), (24, CID), (72, CID), (24, ANN)])
    async def test_what_is_taken_out_of_its_folder_leaves_the_others_in_the_first_run_box_allows_it(
        self, box_api, db, checkpoints, hours, by,
    ) -> None:
        """cid, who works in dan's folders, or ann, an admin who cannot open them, moves 20 files from Dan's, which bob reads, into
        dan's Private. Only dan's own view says where they are now. Until Box lets the app act as dan again they wait, for next to
        no call."""
        company(box_api, db)
        box_api.add_folder("1202", "Private", DAN)
        for folder in (DANS, "1202"):
            box_api.collaborate(folder, CID, role="editor")
        box_api.collaborate(DANS, BOB)
        files = [f"53{n:02}" for n in range(20)]
        for file in files:
            box_api.add_file(file, f"{file}.txt", DAN, parent=DANS)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        refuse_account(box_api, DAN, "terms to accept")
        for file in files:
            move(box_api, file, "1202", told=False)
            tell(box_api, "MOVE", file, by=by)
        for _ in range(hours):
            before = len(box_api.requests)
            await connector.run_sync()
        assert len(content_reads(box_api, before)) <= 6
        assert f"/2.0/users/{DAN}" not in {r.path for r in box_api.requests[before:]}   # known by then: whose trouble it is
        allow_account(box_api, DAN)

        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    async def test_a_change_waits_only_while_all_who_could_tell_are_refused(self, box_api, db, checkpoints) -> None:
        """Finance's share with cid ends, and so does bob's, of which Box logged nothing. Box refuses ann, whose folder it is,
        and dan, who works in it. dan is let in first, and what dan reads tells that bob has lost it, though ann's own change,
        tried before it in that run, finds ann still refused."""
        company(box_api, db)
        box_api.collaborate(FINANCE, BOB)
        box_api.collaborate(FINANCE, DAN, role="editor")
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        for user in (ANN, DAN):
            refuse_account(box_api, user, "terms to accept")
        for user in (BOB, CID):
            unshare(box_api, FINANCE, user)
        tell_share(box_api, "COLLABORATION_REMOVE", FINANCE, CID)
        move(box_api, DOCS, TEAM)
        for _ in range(MAX_MARK_ATTEMPTS + 3):
            await connector.run_sync()
        assert FINANCE in db.readable(mail(BOB)) and FINANCE not in db.readable(mail(CID))
        allow_account(box_api, DAN)

        await connector.run_sync()

        assert FINANCE not in db.readable(mail(BOB))

    @EACH_REFUSAL
    async def test_the_admin_is_told_and_the_run_succeeds(self, box_api, db, checkpoints, how, caplog) -> None:
        connector = await synced(box_api, db, checkpoints)
        publish = with_broker(connector)
        refuse_account(box_api, DAN, how)
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                await platform_full_sync(connector, checkpoints, db)

        [message] = await told(connector, publish)
        assert "some of its active accounts" in message and "@" not in message
        assert {r.source_user_id for r in caplog.records if r.getMessage() == "box.account.refused"} == {DAN}

    async def test_a_wave_of_refusals_is_told_once(self, box_api, db, checkpoints) -> None:
        """A password reset for everyone: each hour's run finds those refused who changed something, others every time."""
        people = [f"u-3{n:02}" for n in range(12)]
        for n, user in enumerate(people):
            add(box_api, db, user)
            box_api.add_folder(f"14{n:02}", "Mine", user)
        connector = await synced(box_api, db, checkpoints)
        publish = with_broker(connector)
        for user in people:
            refuse_account(box_api, user, "a password to reset")
        for n, user in enumerate(people):
            box_api.add_file(f"54{n:02}", "new.txt", user, parent=f"14{n:02}")
            tell(box_api, "UPLOAD", f"54{n:02}", by=user)
            await connector.run_sync()

        assert len(await told(connector, publish)) == 1

    @EACH_REFUSAL
    async def test_what_leaves_its_shared_folder_leaves_its_readers_at_the_next_full_sync(
        self, box_api, db, checkpoints, how,
    ) -> None:
        """dan shares Dan's with bob. own.txt moves to the top of dan's files, and a folder with it, while the app cannot
        ask dan. bob's listing of Dan's no longer holds them, so bob loses them; dan keeps them."""
        company(box_api, db)
        box_api.collaborate(DANS, BOB)
        box_api.add_folder("1201", "Private", DAN, parent=DANS)
        box_api.add_file("2202", "secret.txt", DAN, parent="1201")
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert {OWN, "1201", "2202"} <= db.readable(mail(BOB))
        refuse_account(box_api, DAN, how)
        move(box_api, OWN, "0", told=False)
        move(box_api, "1201", "0", told=False)

        for _ in range(2):
            await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        assert differences(box_api, db, EVERYONE) == {}

    @EACH_REFUSAL
    async def test_a_share_it_ended_unseen_is_ended_by_the_next_full_sync(self, box_api, db, checkpoints, how) -> None:
        """own.txt was shared with bob and with cid, who is still let in, straight and through nobody's folder."""
        company(box_api, db)
        box_api.collaborate(OWN, BOB)
        box_api.collaborate(OWN, CID)
        box_api.add_file("2203", "both.txt", DAN, parent=DANS)
        box_api.collaborate("2203", BOB)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        refuse_account(box_api, DAN, how)
        unshare(box_api, OWN, BOB)
        unshare(box_api, "2203", BOB)

        for _ in range(2):
            await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        assert differences(box_api, db, EVERYONE) == {}

    @EACH_REFUSAL
    async def test_what_a_partner_shares_with_it_alone_is_kept_for_it_alone(self, box_api, db, checkpoints, how) -> None:
        """A partner's folder, shared with dan and with bob; the partner ends bob's share, which no event of ours tells.
        Nobody but dan could show it to the app now."""
        company(box_api, db)
        box_api.add_user("x-pat", "pat@partner.test", "Pat")
        box_api.external_users.add("x-pat")
        box_api.refuse_as_user.add("x-pat")
        box_api.add_folder("1301", "Partner", "x-pat")
        box_api.add_folder("1302", "Deep", "x-pat", parent="1301")
        box_api.add_file("2301", "offer.pdf", "x-pat", parent="1302")
        box_api.collaborate("1301", DAN)
        box_api.collaborate("1301", BOB)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert {"1301", "1302", "2301"} <= db.readable(mail(DAN)) & db.readable(mail(BOB))
        refuse_account(box_api, DAN, how)
        unshare(box_api, "1301", BOB)

        await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        assert differences(box_api, db, EVERYONE) == {}

    async def test_content_box_hides_is_not_kept_for_it(self, box_api, db, checkpoints) -> None:
        """What bob shares with dan, once bob has left and Box hides bob's content from everyone."""
        company(box_api, db)
        box_api.collaborate(BOBS, DAN)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert NOTES in db.readable(mail(DAN))
        refuse_account(box_api, DAN, "terms to accept")
        box_api.set_status(BOB, "inactive")

        await platform_full_sync(connector, checkpoints, db)

        assert differences(box_api, db, [ANN, CID, DAN]) == {}

    async def test_an_account_refused_in_the_middle_of_the_walk_is_kept_and_read_later(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.add_folder("1401", "Dan's too", DAN)
        box_api.add_file("2401", "too.txt", DAN, parent="1401")
        unshare(box_api, DOCS, BOB)
        for after in range(12):
            box_api.refuse_content("terms_of_service_required", 400, as_user=DAN, after=after)
            await platform_full_sync(connector, checkpoints, db)
            assert differences(box_api, db, [ANN, BOB, CID]) == {} and OWN in db.readable(mail(DAN)), after
            allow_account(box_api, DAN)
            for _ in range(4):
                await connector.run_sync()
            assert differences(box_api, db, EVERYONE) == {}, f"refused after {after} reads"

    async def test_an_account_of_nobody_in_pipeshub_changes_nothing_for_the_others(self, box_api, db, checkpoints) -> None:
        """eve has no PipesHub user; bob reads what eve shares. Box refuses eve, and bob's view of it is what counts."""
        company(box_api, db)
        add(box_api, db, "u-eve", pipeshub=False)
        box_api.add_folder("1501", "Eve's", "u-eve")
        box_api.add_file("2501", "eve.txt", "u-eve", parent="1501")
        box_api.collaborate("1501", BOB)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        refuse_account(box_api, "u-eve", "a 401 As-User")
        unshare(box_api, DOCS, BOB)
        await platform_full_sync(connector, checkpoints, db)
        assert differences(box_api, db, EVERYONE) == {} and connector.full_sync_coverage().complete is True

        box_api.add_file("2502", "more.txt", "u-eve", parent="1501")
        tell(box_api, "UPLOAD", "2502", by="u-eve")
        await connector.run_sync()
        allow_account(box_api, "u-eve")
        for _ in range(4):
            await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    async def test_a_group_or_a_share_that_reaches_it_meanwhile_is_not_forgotten(self, box_api, db, checkpoints) -> None:
        """dan joins the group Team is shared with, and is given a partner's folder, in runs in which Box refuses dan."""
        company(box_api, db)
        box_api.add_user("x-pat", "pat@partner.test", "Pat")
        box_api.external_users.add("x-pat")
        box_api.refuse_as_user.add("x-pat")
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        await connector.run_sync()
        refuse_account(box_api, DAN, "terms to accept")
        box_api.memberships["g-team"].append(DAN)
        box_api.add_event("GROUP_ADD_USER", mini(box_api, DAN), additional_details={"group_id": "g-team", "group_name": "Team"})
        box_api.add_folder("1601", "Partner", "x-pat")
        box_api.add_file("2601", "offer.pdf", "x-pat", parent="1601")
        box_api.collaborate("1601", DAN)
        tell_share(box_api, "COLLABORATION_INVITE", "1601", DAN)
        for _ in range(3):
            await connector.run_sync()
        allow_account(box_api, DAN)

        for _ in range(2):
            await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}

    async def test_when_nobody_can_be_acted_as_it_is_the_app_and_nothing_goes(self, box_api, db, checkpoints) -> None:
        """Each account is refused with a code of its own trouble; that they all are is the app's."""
        connector = await synced(box_api, db, checkpoints)
        before = {u: db.readable(mail(u)) for u in EVERYONE}
        for user in EVERYONE:
            refuse_account(box_api, user, "a 401 As-User")
        unshare(box_api, DOCS, BOB)

        await run_may_fail(platform_full_sync(connector, checkpoints, db))

        assert connector.full_sync_coverage().complete is False and "content" in connector._run_failures
        assert {u: db.readable(mail(u)) for u in EVERYONE} == before
        for user in EVERYONE:
            allow_account(box_api, user)
        await connector.run_sync()
        assert box_api.calls("GET", "/2.0/folders/0/items"), "the walk is still owed"

    async def test_an_owed_read_that_cannot_be_kept_leaves_the_walk_owed(self, box_api, db, checkpoints, monkeypatch) -> None:
        connector = await synced(box_api, db, checkpoints)
        refuse_account(box_api, DAN, "terms to accept")
        store = connector.config_service
        write = store.update_config

        async def refused(path: str, *args: object, **kw: object) -> object:
            if path == MARKS_PATH:
                raise RuntimeError("kv store unavailable")
            return await write(path, *args, **kw)

        monkeypatch.setattr(store, "update_config", refused)
        await platform_full_sync(connector, checkpoints, db, partial=True)
        assert checkpoints.cursor() is None and "changes" in connector._run_failures
        monkeypatch.setattr(store, "update_config", write)
        box_api.items[OWN]["name"] = "own-v2.txt"

        for _ in range(3):
            await connector.run_sync()
        allow_account(box_api, DAN)
        for _ in range(4):
            await connector.run_sync()

        assert stored_as_in_box(box_api, db) == {} and marks(checkpoints) == {}

    async def test_what_cannot_be_noted_as_kept_stops_the_unlink(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        refuse_account(box_api, DAN, "terms to accept")
        db.failing.add("get_user_granted_records")

        await run_may_fail(platform_full_sync(connector, checkpoints, db))

        assert connector.full_sync_coverage().complete is False and OWN in db.readable(mail(DAN))

    async def test_an_account_that_left_is_withdrawn_whatever_box_said_before(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        refuse_account(box_api, DAN, "terms to accept")
        await platform_full_sync(connector, checkpoints, db)
        box_api.set_status(DAN, "inactive")

        await connector.run_sync()

        assert db.readable(mail(DAN)) == set() and marks(checkpoints) == {}

    async def test_its_owed_read_is_not_cut_at_the_limit_for_owners_of_stuck_items(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        monkeypatch.setattr("app.connectors.sources.box.events.OWNER_WALK_CALLS_PER_RUN", 3)
        connector = await synced(box_api, db, checkpoints)
        refuse_account(box_api, DAN, "terms to accept")
        await platform_full_sync(connector, checkpoints, db)
        for n in range(8):
            box_api.add_folder(f"171{n}", f"Folder {n}", DAN, parent=DANS)
            box_api.add_file(f"271{n}", f"file-{n}.txt", DAN, parent=f"171{n}")
        allow_account(box_api, DAN)

        for _ in range(3):
            await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and marks(checkpoints) == {}


class TestWhoIsAsked:
    async def test_accounts_refused_before_the_first_that_answers_do_not_make_it_the_apps(
        self, box_api, db, checkpoints,
    ) -> None:
        """Six accounts are refused, the first ones Box lists among them; the seventh still reads."""
        for n in range(6):
            add(box_api, db, f"u-0{n}")
            refuse_account(box_api, f"u-0{n}", "terms to accept")
        company(box_api, db)
        connector = await ready_connector(db, checkpoints)

        await platform_full_sync(connector, checkpoints, db)

        assert len(connector._refused_ids) == 6 and not connector._app_refused
        assert differences(box_api, db, EVERYONE) == {}

    @pytest.fixture
    def day_one(self, box_api, db, checkpoints) -> list[str]:
        """The first eleven accounts Box lists have a password to reset, and ann, bob, cid and dan have done it."""
        people = [f"u-0{n:02}" for n in range(11)]
        for n, user in enumerate(people):
            add(box_api, db, user)
            box_api.add_file(f"05{n:02}", "mine.txt", user)
        return people

    async def test_eleven_refused_at_the_head_of_the_list_do_not_stop_the_others(
        self, box_api, db, checkpoints, monkeypatch, day_one,
    ) -> None:
        monkeypatch.setattr(box_connector, "random", random.Random(1))              # drawn anew each time, the same in every test run
        connector = await synced(box_api, db, checkpoints)
        for n, user in enumerate(day_one):
            refuse_account(box_api, user, "a password to reset")
            box_api.items[f"05{n:02}"]["name"] = "renamed.txt"
            tell(box_api, "RENAME", f"05{n:02}", by=user)
        move(box_api, PLAN, "0")
        new_file(box_api)

        await connector.run_sync()

        assert differences(box_api, db, EVERYONE) == {} and not connector._app_refused
        unshare(box_api, DOCS, BOB)                                                 # no event tells the connector
        await platform_full_sync(connector, checkpoints, db)
        assert connector.full_sync_coverage().complete is True and differences(box_api, db, EVERYONE) == {}

    async def test_who_read_last_in_this_run_is_asked_first(self, box_api, db, checkpoints, monkeypatch, day_one) -> None:
        """However unlucky the draw: ann's change was read before the first refusal, so Box does let the app read."""
        monkeypatch.setattr(box_connector, "random", SimpleNamespace(sample=lambda accounts, n: [a for a in accounts if a in day_one][:n]))
        connector = await synced(box_api, db, checkpoints)
        for user in day_one:
            refuse_account(box_api, user, "a password to reset")
        rename(box_api)
        box_api.add_file("3000", "later.txt", day_one[0])
        tell(box_api, "UPLOAD", "3000", by=day_one[0])

        await connector.run_sync()

        assert connector._refused_ids == {day_one[0]} and not connector._app_refused

    async def test_who_answered_for_one_refused_account_is_asked_for_the_next(self, box_api, db, checkpoints, monkeypatch, day_one) -> None:
        draws = iter([[ANN]])                                                       # lucky once
        monkeypatch.setattr(box_connector, "random", SimpleNamespace(
            sample=lambda accounts, n: next(draws, [a for a in accounts if a in day_one][:n])))
        connector = await synced(box_api, db, checkpoints)
        for user in day_one:
            refuse_account(box_api, user, "a password to reset")
        for n, user in enumerate(day_one[:2]):
            box_api.add_file(f"300{n}", "later.txt", user)
            tell(box_api, "UPLOAD", f"300{n}", by=user)

        await connector.run_sync()

        assert connector._refused_ids == set(day_one[:2]) and not connector._app_refused

    async def test_no_more_than_a_few_are_asked(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        for n in range(40):
            add(box_api, db, f"u-1{n:02}")
        connector = await ready_connector(db, checkpoints)
        box_api.refuse_content(AMBIGUOUS)
        before = len(box_api.requests)

        await run_may_fail(connector.run_sync())

        assert len(content_reads(box_api, before)) == 1 + box_connector.OTHERS_ASKED
