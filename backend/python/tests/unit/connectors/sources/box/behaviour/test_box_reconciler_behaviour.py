"""Box's change events applied by reading Box again (``events.py``), against the fake Box API and graph.

Every scenario runs a full sync first (it walks and anchors the stream), changes Box, stages the events Box logs for
that change in the shapes recorded live (a collaboration's flat source with
``folder_id`` or ``file_id`` and ``user_id`` or ``group_id``, roles capitalised), then runs once more: one poll. What a
PipesHub user reads is compared with what Box lets them read (``box_walk_worlds.differences``).
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from typing import Any

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    ROOT_ID,
    SERVICE_ACCOUNT_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    FakeConfigService,
    ccg_config,
    ready_connector,
    run_may_fail,
)
from box_walk_worlds import add, box_reads, differences, mail, platform_full_sync

from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.core.sync import sync_runner
from app.connectors.sources.box import connector as box_connector_module
from app.connectors.sources.box import events as box_events
from app.connectors.sources.box import governor

PEOPLE = ["u-ann", "u-bob", "u-cat", "u-dee"]
MARKS = f"/services/connectors/{CONNECTOR_ID}/box/marks"


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


def mini(api: FakeBoxApi, user_id: str) -> dict[str, Any]:
    user = api.users[user_id]
    return {"type": "user", "id": user_id, "name": user["name"], "login": user["login"]}


def collab_event(
    api: FakeBoxApi, event_type: str, item_id: str, *, user: str | None = None, group: str | None = None,
    role: str | None = None, collab_id: str = "c-1",
) -> None:
    """A collaboration event as the enterprise stream logs it: flat source, ``owned_by``, the role capitalised."""
    item = api.items[item_id]
    kind = item["type"]
    source: dict[str, Any] = {f"{kind}_id": item_id, f"{kind}_name": item["name"], "owned_by": mini(api, item["owner"]),
                              "parent": {"type": "folder", "id": item["parent"]}}
    extra: dict[str, Any] = {}
    if user:
        source.update(user_id=user, user_name=api.users[user]["name"])
        if event_type in ("COLLABORATION_INVITE", "COLLABORATION_ROLE_CHANGE"):
            extra["accessible_by"] = mini(api, user)
    if group:
        source.update(group_id=group, group_name=api.groups[group]["name"])
    details: dict[str, Any] = {"collab_id": collab_id, "is_performed_by_admin": False}
    if role:
        details["role"] = role
    api.add_event(event_type, source, created_by=mini(api, item["owner"]), additional_details=details, **extra)


def item_event(api: FakeBoxApi, event_type: str, item_id: str, **source: Any) -> None:  # noqa: ANN401
    item = api.items.get(item_id) or api.trash_bin.get(item_id) or {}
    api.add_event(event_type, {
        "item_type": item.get("type", "file"), "item_id": item_id, "item_name": item.get("name", item_id),
        "parent": {"type": "folder", "id": item.get("parent", ROOT_ID)},
        "owned_by": mini(api, item["owner"]) if item.get("owner") in api.users else None, **source,
    }, created_by=mini(api, "u-ann"))


def team(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """ann's Team (with doc.txt) and plan.txt; cat is in Engineering; dee owns Dest."""
    api.resolves_groups = True
    for user_id in PEOPLE:
        add(api, db, user_id)
    api.add_group("g-eng", "Engineering", ("u-cat",))
    api.add_folder("fold-t", "Team", "u-ann")
    api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
    api.add_file("plan", "plan.txt", "u-ann")


async def synced(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore):  # noqa: ANN201
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    assert checkpoints.cursor() is not None
    return connector


def uncollaborate(api: FakeBoxApi, item_id: str, who: str) -> None:
    api.collaborations[item_id] = [c for c in api.collaborations.get(item_id, []) if c["accessible_by"]["id"] != who]


def set_role(api: FakeBoxApi, item_id: str, who: str, role: str) -> None:
    for c in api.collaborations.get(item_id, []):
        if c["accessible_by"]["id"] == who:
            c["role"] = role


def pending(checkpoints: FakeCheckpointStore) -> list[str]:
    return sorted(f"{m['kind']}:{m['id']}" for m in (checkpoints.kv.get(MARKS) or {}).get("marks") or [])


def v2(checkpoints: FakeCheckpointStore) -> dict[str, Any] | None:
    return next((v for k, v in checkpoints.sync_points.items() if k.endswith("/records/event_stream_cursor_v2")), None)


def walks(api: FakeBoxApi, user_id: str = "u-ann") -> int:
    return len([r for r in api.calls("GET", f"/2.0/folders/{ROOT_ID}/items") if r.as_user == user_id])


def calls_since(api: FakeBoxApi, start: int) -> list[str]:
    """The Box calls made since ``start``, outside the run's fixed reads (users, groups and members, the stream)."""
    fixed = ("/2.0/users", "/2.0/groups", "/2.0/events", "/oauth2/token")
    return [f"{r.method} {r.path}" for r in api.requests[start:] if not r.path.startswith(fixed)]


class TestSharesAddedAndRemoved:
    """User and group collaborations, on files and folders, added, removed or given another role, applied
    within one incremental run."""

    @pytest.mark.parametrize("item_id", ["fold-t", "plan"])
    async def test_t1_a_user_share_appears_and_disappears_after_one_run_each(self, box_api, db, checkpoints, item_id) -> None:
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        reached = {item_id, "doc"} if item_id == "fold-t" else {item_id}
        box_api.collaborate(item_id, "u-bob")
        collab_event(box_api, "COLLABORATION_INVITE", item_id, user="u-bob", role="Viewer")

        await connector.run_sync()

        assert reached <= db.readable(mail("u-bob")) and differences(box_api, db, PEOPLE) == {}
        uncollaborate(box_api, item_id, "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", item_id, user="u-bob")

        await connector.run_sync()

        assert not reached & db.readable(mail("u-bob")) and differences(box_api, db, PEOPLE) == {}

    @pytest.mark.parametrize("item_id", ["fold-t", "plan"])
    async def test_t2_a_group_share_removed_takes_its_members_access(self, box_api, db, checkpoints, item_id) -> None:
        """Live J5: the removal names the group by ``group_id`` only."""
        team(box_api, db)
        box_api.collaborate(item_id, "g-eng", kind="group")
        connector = await synced(box_api, db, checkpoints)
        assert item_id in db.readable(mail("u-cat"))
        uncollaborate(box_api, item_id, "g-eng")
        collab_event(box_api, "COLLABORATION_REMOVE", item_id, group="g-eng")

        await connector.run_sync()

        assert item_id not in db.readable(mail("u-cat")) and differences(box_api, db, PEOPLE) == {}

    @pytest.mark.parametrize("item_id", ["fold-t", "plan"])
    async def test_t3_a_role_changed_to_uploader_takes_read_away(self, box_api, db, checkpoints, item_id) -> None:
        """Live J4b: Box logs the role capitalised ("Uploader"); an uploader sees names only."""
        team(box_api, db)
        box_api.collaborate(item_id, "u-bob")
        connector = await synced(box_api, db, checkpoints)
        assert item_id in db.readable(mail("u-bob"))
        set_role(box_api, item_id, "u-bob", "uploader")
        collab_event(box_api, "COLLABORATION_ROLE_CHANGE", item_id, user="u-bob", role="Uploader")

        await connector.run_sync()

        assert item_id not in db.readable(mail("u-bob")) and differences(box_api, db, PEOPLE) == {}

    async def test_a_group_role_change_to_uploader_takes_its_members_read(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("fold-t", "g-eng", kind="group")
        connector = await synced(box_api, db, checkpoints)
        set_role(box_api, "fold-t", "g-eng", "uploader")
        collab_event(box_api, "COLLABORATION_ROLE_CHANGE", "fold-t", group="g-eng", role="Uploader")

        await connector.run_sync()

        assert not {"fold-t", "doc"} & db.readable(mail("u-cat"))

    async def test_another_role_change_is_read_back_without_a_provisional_removal(self, box_api, db, checkpoints) -> None:
        """Only exactly ``uploader`` revokes on read; Previewer still reads."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        set_role(box_api, "fold-t", "u-bob", "previewer")
        collab_event(box_api, "COLLABORATION_ROLE_CHANGE", "fold-t", user="u-bob", role="Previewer")

        await connector.run_sync()

        assert db.removed_principals == [] and "doc" in db.readable(mail("u-bob"))


class TestProvisionalRevocation:
    """A live removal takes the grantee's own grant on the item away as its page is read, before
    any read of the item; the read then writes Box's state."""

    async def test_t4_revocation_applied_on_read(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        at_first_read: list[set[str]] = []
        box_api.flip("/2.0/folders/fold-t", "u-ann", lambda: at_first_read.append(db.readable(mail("u-bob"))))

        await connector.run_sync()

        assert at_first_read == [set()]
        assert db.removed_principals == [("fold-t", "USER", db.app_users[mail("u-bob")].id)]

    async def test_t4_the_revocation_holds_while_the_read_fails_and_the_read_restores_a_grant_box_kept(
        self, box_api, db, checkpoints,
    ) -> None:
        """The event says Bob's share went, but Box still lists him (re-invited, say): the read restores it."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        box_api.fail("GET", "/2.0/folders/fold-t", 503, times=5)

        await connector.run_sync()

        assert "doc" not in db.readable(mail("u-bob")) and pending(checkpoints) == ["item:fold-t"]

        await connector.run_sync()

        assert "doc" in db.readable(mail("u-bob")) and pending(checkpoints) == []

    async def test_replayed_history_never_revokes_on_read(self, box_api, db, checkpoints) -> None:
        """A removal replayed from ``admin_logs`` is only read back."""
        out = box_events.classify({
            "event_type": "COLLABORATION_REMOVE", "event_id": "e-1",
            "source": {"folder_id": "fold-t", "user_id": "u-bob"},
        }, live=False)
        assert out.revocation is None and out.marks[0].replay

    async def test_a_replayed_removal_does_not_take_a_grant_box_still_has(self, box_api, db, checkpoints) -> None:
        """Through the replay: the history says bob's share of plan.txt was removed, but he was invited again;
        a full sync's replay reads it back instead of removing it on read."""
        team(box_api, db)
        box_api.collaborate("plan", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "plan", user="u-bob")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.removed_principals == [] and "plan" in db.readable(mail("u-bob"))

    async def test_a_removal_for_someone_the_graph_does_not_hold_is_left_to_the_read(self, box_api, db, checkpoints) -> None:
        """An external collaborator (no linked account) is not removed on read; the read applies it."""
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        box_api.add_event("COLLABORATION_REMOVE", {"folder_id": "fold-t", "folder_name": "Team", "user_id": "ext-1",
                                                   "user_name": "Outsider", "owned_by": mini(box_api, "u-ann")})

        await connector.run_sync()

        assert db.removed_principals == [] and pending(checkpoints) == []

    async def test_t5_a_pending_revocation_survives_a_platform_full_sync_and_the_next_run_walks(
        self, box_api, db, checkpoints, governor_clock,
    ) -> None:
        """The item's collaborators cannot be read (503 for good): the removal stands from the moment its page is read,
        through a platform full sync whose preparation deletes every sync point, and the walk stays owed.

        With the rate governor, the endless 503s open ann's breaker, which refuses bulk work: the run right after refuses
        the owed walk, which stays owed, and the removal still stands. A cooled breaker lets probes through, and a probe
        that fails opens it again, so the walk waits for Box to answer: once it does, the next run walks."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        box_api.fail("GET", "/2.0/folders/fold-t/collaborations", 503, times=10_000)

        await connector.run_sync()

        assert not {"fold-t", "doc"} & db.readable(mail("u-bob"))
        assert pending(checkpoints) == ["item:fold-t"]

        await platform_full_sync(connector, checkpoints, db)

        assert not {"fold-t", "doc"} & db.readable(mail("u-bob"))
        assert v2(checkpoints)["reasons"] == ["walk-incomplete"] and checkpoints.cursor() is None
        assert connector.governor.snapshot()["lanes"]["u-ann"]["breaker"] == "open"
        before = walks(box_api)

        await connector.run_sync()

        assert walks(box_api) == before and connector.governor.snapshot()["refused"]
        assert v2(checkpoints)["reasons"] == ["walk-incomplete"] and checkpoints.cursor() is None
        assert not {"fold-t", "doc"} & db.readable(mail("u-bob"))

        await governor_clock.sleep(governor.BREAKER_COOL)
        await connector.run_sync()
        assert walks(box_api) == before and v2(checkpoints)["reasons"] == ["walk-incomplete"]

        box_api.faults.clear()
        await governor_clock.sleep(governor.BREAKER_COOL)
        await connector.run_sync()

        assert walks(box_api) == before + 1
        assert not {"fold-t", "doc"} & db.readable(mail("u-bob")) and pending(checkpoints) == []


class TestRollback:
    """While anything is owed, the v1 position is withheld, so a build rolled back to
    (which decides by that position alone) walks."""

    async def test_t6_a_pending_narrowing_mark_withholds_the_v1_position(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        box_api.fail("GET", "/2.0/folders/fold-t", 503, times=5)

        await connector.run_sync()

        assert checkpoints.cursor() is None
        assert v2(checkpoints)["reasons"] == ["v2-marks"] and v2(checkpoints)["position"] == box_api.stream_head
        assert "doc" not in db.readable(mail("u-bob"))
        before = walks(box_api)

        await connector.run_sync()                      # this build does not walk for v2-marks

        assert walks(box_api) == before and pending(checkpoints) == []
        assert checkpoints.cursor()["cursor"] == box_api.stream_head and v2(checkpoints) is None

    @pytest.mark.parametrize("reason", ["gap", "walk-incomplete", "v2-repair", "v2-marks", "a-later-builds-reason"])
    async def test_every_reason_withholds_the_v1_position_and_this_build_walks_for_all_but_v2_marks(
        self, box_api, db, checkpoints, reason,
    ) -> None:
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        key = next(k for k in checkpoints.sync_points if k.endswith("/records/event_stream_cursor"))
        position = checkpoints.sync_points[key]
        checkpoints.sync_points[key + "_v2"] = {
            "version": 1, "reasons": [reason], "generation": "", "anchor_cursor": "", "anchor_taken_at": 0,
            "position": position["cursor"], "position_updated_at": position["cursor_updated_at"],
        }
        del checkpoints.sync_points[key]               # as WalkState.owe leaves it
        before = walks(box_api)

        await connector.run_sync()

        assert walks(box_api) == before + (0 if reason == "v2-marks" else 1)
        assert checkpoints.cursor() is not None and v2(checkpoints) is None

    async def test_an_older_build_takes_v2_marks_as_a_walk_reason(self) -> None:
        """The build before this one knows only walk-incomplete and gap: v2-marks is unknown to it, so it walks once."""
        from app.connectors.sources.box.state import OwedWalk

        owed = OwedWalk.from_doc({"reasons": ["v2-marks"], "position": "12", "position_updated_at": 5})
        assert owed.walk_reasons == set() and owed.position.cursor == "12"
        assert {"v2-marks"} - {"walk-incomplete", "gap"} == {"v2-marks"}


class TestMoves:
    """A known folder moved is read again on its own; what is under it follows from
    the graph."""

    def world(self, api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
        team(api, db)
        api.add_folder("fold-s", "Sub", "u-ann", parent="fold-t")
        api.add_file("deep", "deep.txt", "u-ann", parent="fold-s")
        api.collaborate("fold-t", "u-bob")
        api.add_folder("fold-d", "Dest", "u-dee")
        api.collaborate("fold-d", "u-cat")

    async def test_t7_a_folder_moved_across_owners(self, box_api, db, checkpoints, monkeypatch) -> None:
        """Team moves into dee's Dest, shared with cat. ann loses it; dee and cat gain it; bob keeps it (his share
        of Team moved with it). Every write between the event and the end only under-admits."""
        self.world(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        for item_id in ("fold-t", "doc", "fold-s", "deep"):
            box_api.items[item_id]["owner"] = "u-dee"
        box_api.items["fold-t"]["parent"] = "fold-d"
        item_event(box_api, "MOVE", "fold-t")
        monkeypatch.setattr(box_events, "REWRITE_BATCH", 1)
        extras: list[dict[str, set[str]]] = []
        write = db.on_new_records

        async def checked(batch: list) -> None:
            await write(batch)
            extras.append({u: d["extra"] for u, d in differences(box_api, db, PEOPLE).items() if d["extra"]})

        db.on_new_records = checked
        start = len(box_api.requests)

        await connector.run_sync()

        assert differences(box_api, db, PEOPLE) == {}
        assert not {"fold-t", "doc", "deep"} & db.readable(mail("u-ann"))
        assert {"fold-t", "doc", "deep"} <= db.readable(mail("u-cat")) & db.readable(mail("u-dee"))
        # Only the old owner over-reads, only what is not rewritten yet, less after each write, nothing at the end.
        assert all(set(e) <= {"u-ann"} for e in extras), extras
        sizes = [len(e.get("u-ann", ())) for e in extras]
        assert sizes == sorted(sizes, reverse=True) and sizes[-1] == 0, sizes
        assert {db.records[i].external_record_group_id for i in ("fold-t", "doc", "fold-s", "deep")} == {"u-dee"}
        assert [[p.email for p in db.records[i].owners] for i in ("doc", "deep")] == [[mail("u-dee")]] * 2
        # A move across owners lists the moved folders as the new owner (one page each here), on top of the
        # folder's own read and its collaborators'. Nothing stored before needs a collaborator read.
        calls = calls_since(box_api, start)
        assert calls == ["GET /2.0/folders/fold-t", "GET /2.0/folders/fold-t/collaborations",
                         "GET /2.0/folders/fold-t/items", "GET /2.0/folders/fold-s/items"], calls

    async def test_without_the_regroup_the_old_owner_keeps_the_moved_tree(self, box_api, db, checkpoints, monkeypatch) -> None:
        """Negative control: with the descendants left in ann's drive, she still reads them."""
        self.world(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        for item_id in ("fold-t", "doc", "fold-s", "deep"):
            box_api.items[item_id]["owner"] = "u-dee"
        box_api.items["fold-t"]["parent"] = "fold-d"
        item_event(box_api, "MOVE", "fold-t")
        async def folder_only(self: Any, owner: str, entry: dict, update: Any, ds: Any) -> None:  # noqa: ANN401
            await self.c.data_entities_processor.on_new_records([(update.record, update.new_permissions or [])])

        monkeypatch.setattr(box_events.EventReconciler, "_regroup_from_listing", folder_only)

        await connector.run_sync()

        assert {"doc", "deep"} <= db.readable(mail("u-ann"))

    async def test_a_folder_moved_or_renamed_within_its_owner_rewrites_paths_only(self, box_api, db, checkpoints) -> None:
        self.world(box_api, db)
        box_api.add_folder("fold-o", "Other", "u-ann")
        connector = await synced(box_api, db, checkpoints)
        box_api.items["fold-t"]["parent"] = "fold-o"
        box_api.items["fold-t"]["name"] = "Team 2"
        item_event(box_api, "MOVE", "fold-t")
        start = len(box_api.requests)

        await connector.run_sync()

        assert differences(box_api, db, PEOPLE) == {}
        assert db.records["deep"].path == db.records["fold-t"].path + "/Sub/deep.txt"
        assert db.records["fold-t"].path.endswith("/Other/Team 2")
        assert db.records["deep"].external_record_group_id == "u-ann"
        assert len(calls_since(box_api, start)) <= 3, calls_since(box_api, start)
        assert not [c for c in calls_since(box_api, start) if c.endswith("/items")]          # no subtree listing

    async def test_a_file_moved_out_of_a_shared_folder_loses_its_readers(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        box_api.items["doc"]["parent"] = ROOT_ID
        item_event(box_api, "MOVE", "doc")

        await connector.run_sync()

        assert "doc" not in db.readable(mail("u-bob")) and differences(box_api, db, PEOPLE) == {}

    async def test_an_unknown_folder_moved_in_is_walked_as_its_owner(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        box_api.add_folder("fold-n", "New", "u-ann", parent="fold-t")
        box_api.add_file("new-doc", "new.txt", "u-ann", parent="fold-n")
        item_event(box_api, "MOVE", "fold-n")

        await connector.run_sync()

        assert {"fold-n", "new-doc"} <= db.readable(mail("u-bob")) and differences(box_api, db, PEOPLE) == {}


class TestGroupsAndUsers:
    async def test_t8_a_new_group_granted_between_refreshes_reaches_its_members(self, box_api, db, checkpoints) -> None:
        """A group logs only COLLABORATION_ACCEPT when granted (36 row 3). Created after the run read its groups, it is
        stored before the folder's read, which would otherwise drop its grant."""
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)

        def made_mid_run() -> None:
            box_api.add_group("g-new", "New team", ("u-dee",))
            box_api.collaborate("fold-t", "g-new", kind="group")
            collab_event(box_api, "COLLABORATION_ACCEPT", "fold-t", group="g-new")

        box_api.flip("/2.0/events", None, made_mid_run)

        await connector.run_sync()

        assert {"fold-t", "doc"} <= db.readable(mail("u-dee")) and differences(box_api, db, PEOPLE) == {}

    async def test_t9_a_member_removed_with_no_event_loses_access_by_the_next_run(self, box_api, db, checkpoints) -> None:
        """Each run reads every group's members, so the bound is one poll."""
        team(box_api, db)
        box_api.collaborate("fold-t", "g-eng", kind="group")
        connector = await synced(box_api, db, checkpoints)
        box_api.memberships["g-eng"].remove("u-cat")

        await connector.run_sync()

        assert not {"fold-t", "doc"} & db.readable(mail("u-cat"))

    async def test_a_member_removed_after_the_runs_group_read_is_read_again_from_its_event(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("fold-t", "g-eng", kind="group")
        connector = await synced(box_api, db, checkpoints)

        def removed_mid_run() -> None:
            box_api.memberships["g-eng"].remove("u-cat")
            box_api.add_event("GROUP_REMOVE_USER", mini(box_api, "u-cat"),
                              additional_details={"group_id": "g-eng", "group_name": "Engineering"})

        box_api.flip("/2.0/events", None, removed_mid_run)

        await connector.run_sync()

        assert not {"fold-t", "doc"} & db.readable(mail("u-cat"))

    async def test_a_group_box_answers_404_for_is_deleted(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("fold-t", "g-eng", kind="group")
        connector = await synced(box_api, db, checkpoints)

        def deleted_mid_run() -> None:
            box_api.groups.pop("g-eng")
            box_api.memberships.pop("g-eng")
            box_api.add_event("GROUP_DELETION", {"id": "g-eng", "type": "group", "name": "Engineering"})

        box_api.flip("/2.0/events", None, deleted_mid_run)

        await connector.run_sync()

        assert "g-eng" in db.deleted_groups and not {"fold-t", "doc"} & db.readable(mail("u-cat"))

    async def test_a_user_added_to_a_group_is_owed_a_read_of_their_root(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        box_api.memberships["g-eng"].append("u-dee")
        box_api.add_event("GROUP_ADD_USER", mini(box_api, "u-dee"),
                          additional_details={"group_id": "g-eng", "group_name": "Engineering"})

        before = walks(box_api, "u-dee")

        await connector.run_sync()

        # Read as dee in the same run (the walk's discovery of a user's root), and the mark goes once that read completes.
        assert walks(box_api, "u-dee") == before + 1
        assert f"/services/connectors/{CONNECTOR_ID}/box/seer_marks" not in checkpoints.kv

    async def test_an_account_edited_to_inactive_is_withdrawn_in_that_run(self, box_api, db, checkpoints) -> None:
        """One GET /users/{id}; an account that cannot sign in loses the connector and its grants now."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)

        def deactivated_mid_run() -> None:
            box_api.set_status("u-bob", "inactive")
            box_api.add_event("EDIT_USER", mini(box_api, "u-bob"))

        box_api.flip("/2.0/events", None, deactivated_mid_run)

        await connector.run_sync()

        reads = box_api.calls("GET", "/2.0/users/u-bob")
        assert len(reads) == 1 and "status" in reads[0].query["fields"]
        assert "is_collaborated_content_available_when_owner_inactive" in reads[0].query["fields"]
        assert [e for e, _ in db.withdrawn] == [mail("u-bob")]
        assert not db.readable(mail("u-bob"))

    async def test_a_member_who_leaves_a_group_loses_its_shares_from_their_shared_with_me(self, box_api, db, checkpoints) -> None:
        """Team, shared with Engineering, sits at the root of cat and bob. cat leaves: the run reads cat's root once and
        Team leaves cat's "Shared with Me", with its access; bob, still a member, keeps both."""
        team(box_api, db)
        box_api.memberships["g-eng"].append("u-bob")
        box_api.collaborate("fold-t", "g-eng", kind="group")
        connector = await synced(box_api, db, checkpoints)
        assert {f"0S:{mail('u-cat')}", f"0S:{mail('u-bob')}"} <= db.shared_links["fold-t"]
        box_api.memberships["g-eng"].remove("u-cat")
        box_api.add_event("GROUP_REMOVE_USER", mini(box_api, "u-cat"),
                          additional_details={"group_id": "g-eng", "group_name": "Engineering"})
        before = walks(box_api, "u-cat")

        await connector.run_sync()

        assert f"0S:{mail('u-cat')}" not in db.shared_links["fold-t"]
        assert f"0S:{mail('u-bob')}" in db.shared_links["fold-t"]
        assert not {"fold-t", "doc"} & db.readable(mail("u-cat"))
        assert {"fold-t", "doc"} <= db.readable(mail("u-bob"))
        assert differences(box_api, db, PEOPLE) == {}
        assert walks(box_api, "u-cat") == before + 1
        assert f"/services/connectors/{CONNECTOR_ID}/box/seer_marks" not in checkpoints.kv

    async def test_a_leavers_root_read_that_could_not_be_stored_holds_the_stream(self, box_api, db, checkpoints) -> None:
        """cat leaves Engineering while KV refuses the root read that event owes: the stream stays before the event,
        and the next run, with KV back, reads it again and Team leaves cat's "Shared with Me", with its access."""
        team(box_api, db)
        box_api.collaborate("fold-t", "g-eng", kind="group")
        store = SeerMarksRefused(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        connector = await ready_connector(db, checkpoints, config_service=store)
        await connector.run_sync()
        box_api.memberships["g-eng"].remove("u-cat")
        box_api.add_event("GROUP_REMOVE_USER", mini(box_api, "u-cat"),
                          additional_details={"group_id": "g-eng", "group_name": "Engineering"})
        store.refusing = True

        await connector.run_sync()

        assert checkpoints.cursor()["cursor"] != box_api.stream_head
        store.refusing = False

        await connector.run_sync()

        assert f"0S:{mail('u-cat')}" not in db.shared_links["fold-t"]
        assert not {"fold-t", "doc"} & db.readable(mail("u-cat"))
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_direct_grantees_root_read_that_could_not_be_stored_holds_the_stream(self, box_api, db, checkpoints) -> None:
        """Team is shared with cat directly while KV refuses the root read that share owes: the stream stays before
        the event, and the next run, with KV back, reads it again and Team joins cat's "Shared with Me"."""
        team(box_api, db)
        store = SeerMarksRefused(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        connector = await ready_connector(db, checkpoints, config_service=store)
        await connector.run_sync()
        assert f"0S:{mail('u-cat')}" not in db.shared_links.get("fold-t", set())
        box_api.collaborate("fold-t", "u-cat")
        collab_event(box_api, "COLLABORATION_INVITE", "fold-t", user="u-cat", role="viewer")
        store.refusing = True

        await connector.run_sync()

        assert checkpoints.cursor()["cursor"] != box_api.stream_head
        store.refusing = False

        await connector.run_sync()

        assert f"0S:{mail('u-cat')}" in db.shared_links["fold-t"]
        assert {"fold-t", "doc"} <= db.readable(mail("u-cat"))
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_member_who_leaves_a_group_keeps_a_folder_also_shared_with_them(self, box_api, db, checkpoints) -> None:
        """cat leaves Engineering but has their own share of Team: Team is still at cat's root, so it stays in their
        "Shared with Me"."""
        team(box_api, db)
        box_api.collaborate("fold-t", "g-eng", kind="group")
        box_api.collaborate("fold-t", "u-cat")
        connector = await synced(box_api, db, checkpoints)
        assert f"0S:{mail('u-cat')}" in db.shared_links["fold-t"]
        box_api.memberships["g-eng"].remove("u-cat")
        box_api.add_event("GROUP_REMOVE_USER", mini(box_api, "u-cat"),
                          additional_details={"group_id": "g-eng", "group_name": "Engineering"})

        await connector.run_sync()

        assert f"0S:{mail('u-cat')}" in db.shared_links["fold-t"]
        assert {"fold-t", "doc"} <= db.readable(mail("u-cat"))
        assert differences(box_api, db, PEOPLE) == {}

    async def test_a_removed_share_leaves_the_collaborators_shared_with_me(self, box_api, db, checkpoints) -> None:
        """ann takes bob's share of Team: Team leaves bob's "Shared with Me" with its access; plan, still shared with
        bob, stays."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        box_api.collaborate("plan", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        assert f"0S:{mail('u-bob')}" in db.shared_links["fold-t"]
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")

        await connector.run_sync()

        assert f"0S:{mail('u-bob')}" not in db.shared_links["fold-t"]
        assert f"0S:{mail('u-bob')}" in db.shared_links["plan"]
        assert db.readable(mail("u-bob")) == {"plan"}
        assert differences(box_api, db, PEOPLE) == {}
        assert f"/services/connectors/{CONNECTOR_ID}/box/seer_marks" not in checkpoints.kv

    async def test_a_leavers_shared_with_me_is_checked_again_after_a_graph_fault(self, box_api, db, checkpoints) -> None:
        """The unlink fails: the mark stays, and the next run unlinks."""
        team(box_api, db)
        box_api.collaborate("fold-t", "g-eng", kind="group")
        connector = await synced(box_api, db, checkpoints)
        box_api.memberships["g-eng"].remove("u-cat")
        box_api.add_event("GROUP_REMOVE_USER", mini(box_api, "u-cat"),
                          additional_details={"group_id": "g-eng", "group_name": "Engineering"})
        db.failing.add("unlink_shared_records_except")

        await connector.run_sync()

        assert f"0S:{mail('u-cat')}" in db.shared_links["fold-t"]
        assert checkpoints.kv.get(f"/services/connectors/{CONNECTOR_ID}/box/seer_marks") == {"u-cat": "left"}
        db.failing.discard("unlink_shared_records_except")

        await connector.run_sync()

        assert f"0S:{mail('u-cat')}" not in db.shared_links["fold-t"]
        assert f"/services/connectors/{CONNECTOR_ID}/box/seer_marks" not in checkpoints.kv

    async def test_a_joiner_finds_a_stored_group_share_in_their_shared_with_me(self, box_api, db, checkpoints) -> None:
        """Team, ann's and already stored, is shared with Ops; cat joins Ops. Team is at cat's root now, so it joins
        cat's "Shared with Me" from the one listing of that root: no item is read for it."""
        team(box_api, db)
        box_api.add_group("g-ops", "Ops", ("u-bob",))
        box_api.collaborate("fold-t", "g-ops", kind="group")
        connector = await synced(box_api, db, checkpoints)
        assert f"0S:{mail('u-cat')}" not in db.shared_links["fold-t"]
        box_api.memberships["g-ops"].append("u-cat")
        box_api.add_event("GROUP_ADD_USER", mini(box_api, "u-cat"),
                          additional_details={"group_id": "g-ops", "group_name": "Ops"})
        start = len(box_api.requests)

        await connector.run_sync()

        assert f"0S:{mail('u-cat')}" in db.shared_links["fold-t"]
        assert f"0S:{mail('u-cat')}" not in db.shared_links["doc"]
        assert {"fold-t", "doc"} <= db.readable(mail("u-cat"))
        assert differences(box_api, db, PEOPLE) == {}
        assert calls_since(box_api, start) == [f"GET /2.0/folders/{ROOT_ID}/items"]
        assert f"/services/connectors/{CONNECTOR_ID}/box/seer_marks" not in checkpoints.kv

    async def test_a_user_who_joins_one_group_and_leaves_another_gets_both(self, box_api, db, checkpoints) -> None:
        """In one poll cat joins Ops (which holds plan) and leaves Engineering (which holds Team): one mark owes both the
        join's walk and the leave's check, so plan joins cat's "Shared with Me" and Team leaves it."""
        team(box_api, db)
        box_api.add_group("g-ops", "Ops", ())
        box_api.collaborate("fold-t", "g-eng", kind="group")
        box_api.collaborate("plan", "g-ops", kind="group")
        connector = await synced(box_api, db, checkpoints)
        box_api.memberships["g-ops"].append("u-cat")
        box_api.add_event("GROUP_ADD_USER", mini(box_api, "u-cat"),
                          additional_details={"group_id": "g-ops", "group_name": "Ops"})
        box_api.memberships["g-eng"].remove("u-cat")
        box_api.add_event("GROUP_REMOVE_USER", mini(box_api, "u-cat"),
                          additional_details={"group_id": "g-eng", "group_name": "Engineering"})

        await connector.run_sync()

        assert f"0S:{mail('u-cat')}" not in db.shared_links["fold-t"]
        assert f"0S:{mail('u-cat')}" in db.shared_links["plan"]
        assert db.readable(mail("u-cat")) == {"plan"}
        assert differences(box_api, db, PEOPLE) == {}
        assert f"/services/connectors/{CONNECTOR_ID}/box/seer_marks" not in checkpoints.kv

    def test_the_connector_never_opens_the_app_to_the_org_team(self) -> None:
        """grants re-added for a withdrawn account stay inert while Box's app has no All-team gate edge."""
        names = set()
        for module in (box_connector_module, box_events):
            tree = ast.parse(Path(inspect.getfile(module)).read_text())
            names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert not {"ensure_team_app_edge", "open_app_to_org_team"} & names


class TestOrderAndCost:
    async def test_t10_out_of_order_and_repeated_events_settle_to_what_box_shows(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")
        box_api.collaborate("plan", "u-bob")
        collab_event(box_api, "COLLABORATION_INVITE", "plan", user="u-bob", role="Viewer")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        box_api.events.reverse()
        box_api.events.extend(dict(e) for e in list(box_api.events))

        await connector.run_sync()

        assert differences(box_api, db, PEOPLE) == {}
        assert len(box_api.calls("GET", "/2.0/folders/fold-t")) == 1

    async def test_t10_a_mark_newer_than_a_kept_one_reads_again(self, box_api, db, checkpoints) -> None:
        """A mark kept from an earlier run is merged with a newer one on the same item, and read once, after the stream."""
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        box_api.add_file("late", "late.txt", "u-ann", parent="fold-t")
        item_event(box_api, "UPLOAD", "late")
        # The rate governor tries each 5xx again: the read fails for the whole first run, and works from the second.
        box_api.fail("GET", "/2.0/files/late", 503, times=10_000)
        await connector.run_sync()
        assert pending(checkpoints) == ["item:late"] and "late" not in db.records
        box_api.faults.clear()
        box_api.items["late"]["name"] = "later.txt"
        item_event(box_api, "RENAME", "late")
        start = len(box_api.requests)

        await connector.run_sync()

        assert db.records["late"].record_name == "later.txt" and pending(checkpoints) == []
        # Marks are applied once the stream is read: the kept mark and the rename are read once, after every poll.
        reads = [i for i, r in enumerate(box_api.requests[start:]) if r.path == "/2.0/files/late"]
        polls = [i for i, r in enumerate(box_api.requests[start:]) if r.path == "/2.0/events"]
        assert len(reads) == 1 and polls and min(reads) > max(polls)

    async def test_t11_a_known_folder_renamed_costs_at_most_three_calls_and_reads_nothing_below(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        for n in range(30):
            box_api.add_file(f"f-{n}", f"{n}.txt", "u-ann", parent="fold-t")
        connector = await synced(box_api, db, checkpoints)
        box_api.items["fold-t"]["name"] = "Renamed"
        item_event(box_api, "RENAME", "fold-t")
        item_event(box_api, "DOWNLOAD", "doc")
        item_event(box_api, "PREVIEW", "doc")
        start = len(box_api.requests)

        await connector.run_sync()

        assert len(calls_since(box_api, start)) <= 3, calls_since(box_api, start)
        assert db.records["f-7"].path == db.records["fold-t"].path + "/7.txt" and "Renamed" in db.records["f-7"].path

    async def test_t12_a_failing_item_never_holds_the_stream_and_is_applied_after_recovery(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        box_api.add_file("new-1", "one.txt", "u-ann")
        box_api.add_file("new-2", "two.txt", "u-ann")
        item_event(box_api, "UPLOAD", "new-1")
        item_event(box_api, "UPLOAD", "new-2")
        box_api.fail("GET", "/2.0/files/new-1", 503, times=5)

        await connector.run_sync()

        assert "new-2" in db.records and "new-1" not in db.records
        assert checkpoints.cursor()["cursor"] == box_api.stream_head and pending(checkpoints) == ["item:new-1"]

        await connector.run_sync()

        assert "new-1" in db.records and pending(checkpoints) == []


class TestDeletes:
    """A delete is applied when its page is read; a restore reads the item again."""

    async def test_a_delete_is_applied_even_while_the_group_list_cannot_be_read(self, box_api, db, checkpoints) -> None:
        """Marks wait for a complete group list; a delete does not."""
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        box_api.trash("plan")
        item_event(box_api, "DELETE", "plan")
        box_api.fail("GET", "/2.0/groups", 503, times=5)

        await connector.run_sync()

        assert "plan" not in db.records

    async def test_a_delete_is_applied_before_any_read_of_the_page(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        box_api.trash("plan")
        item_event(box_api, "DELETE", "plan")
        box_api.add_file("new-1", "one.txt", "u-ann")
        item_event(box_api, "UPLOAD", "new-1")
        gone_at_first_read: list[bool] = []
        box_api.flip("/2.0/files/new-1", "u-ann", lambda: gone_at_first_read.append("plan" not in db.records))

        await connector.run_sync()

        assert gone_at_first_read == [True] and "plan" not in db.records

    async def test_a_delete_then_a_restore_on_one_page_keeps_the_item(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        item_event(box_api, "DELETE", "plan")
        item_event(box_api, "UNDELETE", "plan")

        await connector.run_sync()

        assert "plan" in db.records


class TestStreamGap:
    """Box refusing the stored position walks in the same run, from an anchor taken
    before the walk."""

    async def test_t13_a_gap_walks_in_the_same_run_and_applies_the_removal_it_hid(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")                 # its event is in the part Box no longer holds
        box_api.rejected_positions.add(checkpoints.cursor()["cursor"])
        item_event(box_api, "DOWNLOAD", "doc")                     # the stream has moved on since
        before = walks(box_api)

        await connector.run_sync()

        assert walks(box_api) == before + 1
        assert "doc" not in db.readable(mail("u-bob")) and differences(box_api, db, PEOPLE) == {}
        assert checkpoints.cursor()["cursor"] not in box_api.rejected_positions

    async def test_a_removal_made_during_the_gap_walk_is_applied_after_it(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("plan", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        box_api.rejected_positions.add(checkpoints.cursor()["cursor"])

        def removed_during_the_walk() -> None:
            uncollaborate(box_api, "plan", "u-bob")
            collab_event(box_api, "COLLABORATION_REMOVE", "plan", user="u-bob")

        box_api.flip(f"/2.0/folders/{ROOT_ID}/items", "u-cat", removed_during_the_walk)
        await connector.run_sync()

        await connector.run_sync()

        assert "plan" not in db.readable(mail("u-bob")) and differences(box_api, db, PEOPLE) == {}

    async def test_a_gap_walk_stopped_by_the_budget_tells_the_admin(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        box_api.rejected_positions.add(checkpoints.cursor()["cursor"])
        connector._walk_budget = lambda: False

        await connector.run_sync()

        codes = [i.code for i in connector.last_action_items or []]
        assert "box_gap_walk_stopped" in codes

    async def test_changes_are_applied_with_the_bulk_budget_spent(self, box_api, db, checkpoints) -> None:
        """Narrowing work is incremental, never bulk: the cap that stops a walk does not stop a revocation."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        connector._walk_budget = lambda: False
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")

        await connector.run_sync()

        assert "doc" not in db.readable(mail("u-bob")) and pending(checkpoints) == []


class TestDurableMarks:
    async def test_marks_survive_a_platform_full_syncs_prep_and_are_applied_before_it_walks(
        self, box_api, db, checkpoints,
    ) -> None:
        team(box_api, db)
        box_api.collaborate("plan", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "plan", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "plan", user="u-bob")
        box_api.fail("GET", "/2.0/files/plan", 503, times=5)
        await connector.run_sync()
        assert pending(checkpoints) == ["item:plan"]
        start = len(box_api.requests)

        await platform_full_sync(connector, checkpoints, db)

        order = [r.path for r in box_api.requests[start:] if r.path in ("/2.0/files/plan", f"/2.0/folders/{ROOT_ID}/items")]
        assert order[0] == "/2.0/files/plan" and pending(checkpoints) == []
        assert "plan" not in db.readable(mail("u-bob"))

    async def test_a_settled_connector_keeps_nothing_in_kv(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        box_api.add_file("new-1", "one.txt", "u-ann")
        item_event(box_api, "UPLOAD", "new-1")

        await connector.run_sync()

        assert MARKS not in checkpoints.kv


class TestUpgrade:
    async def test_the_first_run_after_an_upgrade_walks_once(self, box_api, db, checkpoints) -> None:
        """A v1 position and no completed walk under this build: the first run walks, then runs read the stream.
        Until that walk completes no event is applied, so a move is never regrouped from records an earlier build stored
        with no parent."""
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        engine = next(k for k in checkpoints.sync_points if k.endswith("/records/walk_engine"))
        del checkpoints.sync_points[engine]
        before = walks(box_api)

        await connector.run_sync()
        await connector.run_sync()

        assert walks(box_api) == before + 1

    async def test_t15_a_new_connector_each_run_with_no_user_list_applies_nothing_and_keeps_the_owner(
        self, box_api, db, checkpoints,
    ) -> None:
        """In external mode: a run whose user list fails reads no event, so no item is written through a
        collaborator; the next run, with the list, applies the change with the owner's drive kept."""
        team(box_api, db)
        store = FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        first = await ready_connector(db, checkpoints, config_service=store)
        await first.run_sync()
        box_api.collaborate("plan", "u-bob")
        collab_event(box_api, "COLLABORATION_INVITE", "plan", user="u-bob", role="Viewer")
        box_api.fail("GET", "/2.0/users", 503, times=5)

        second = await ready_connector(db, checkpoints, config_service=store)
        await second.run_sync()

        assert "plan" not in db.readable(mail("u-bob"))
        third = await ready_connector(db, checkpoints, config_service=store)
        await third.run_sync()
        assert db.records["plan"].external_record_group_id == "u-ann"
        assert "plan" in db.readable(mail("u-bob")) and "plan" in db.readable(mail("u-ann"))


class SeerMarksRefused(FakeConfigService):
    """While ``refusing``, KV refuses writes of the seer marks (every other key works)."""

    refusing = False

    async def set_config(self, path: str, value: object, **kw: object) -> bool:
        if self.refusing and path.endswith("/box/seer_marks"):
            return False
        return await super().set_config(path, value, **kw)


def test_box_reads_is_the_oracle_used() -> None:
    """The oracle these tests compare with is the walk tests' one (an uploader reads nothing)."""
    api = FakeBoxApi()
    api.add_user("u-1", "1@acme.test")
    api.add_user("u-2", "2@acme.test")
    api.add_file("f", "f.txt", "u-1")
    api.collaborate("f", "u-2", role="uploader")
    assert box_reads(api, "u-2") == set() and SERVICE_ACCOUNT_ID


class TestCrossOwnerListing:
    """A folder moved across owners is listed as the new owner, and only what the listing returns is handed over.
    The first two cases are the shapes fresh seeds 142515 and 141885 found in the regroup from the graph."""

    def world(self, api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
        TestMoves().world(api, db)

    def move_team_to_dee(self, api: FakeBoxApi) -> None:
        for item_id in [i for i in api.items if i in ("fold-t", "doc", "fold-s", "deep", "stale", "new-1")]:
            api.items[item_id]["owner"] = "u-dee"
        api.items["fold-t"]["parent"] = "fold-d"
        item_event(api, "MOVE", "fold-t")

    async def test_a_stale_record_under_the_moved_folder_is_not_handed_to_the_new_owner(self, box_api, db, checkpoints) -> None:
        """142515: stale.txt left Box with no event (inside a gap, say), so it is still stored under Team. Team moves into
        dee's Dest: dee and Dest's collaborator cat must not read it; ann, its earlier reader, may until the unlink."""
        self.world(box_api, db)
        box_api.add_file("stale", "stale.txt", "u-ann", parent="fold-s")
        connector = await synced(box_api, db, checkpoints)
        box_api.items.pop("stale")
        self.move_team_to_dee(box_api)

        await connector.run_sync()

        assert "stale" not in db.readable(mail("u-dee")) | db.readable(mail("u-cat"))
        assert db.records["stale"].external_record_group_id == "u-ann"
        assert {"fold-t", "doc", "fold-s", "deep"} <= db.readable(mail("u-dee")) & db.readable(mail("u-cat"))
        extra = {u: d["extra"] for u, d in differences(box_api, db, PEOPLE).items() if d["extra"]}
        assert extra in ({}, {"u-ann": {"stale"}}), extra

    async def test_a_shared_item_stored_without_the_folders_between_is_reached(self, box_api, db, checkpoints) -> None:
        """141885: zed (no PipesHub user) owns Top > Mid > x.txt; x.txt alone is shared with bob, so the walk stores it
        under Mid without storing Mid. An upload in Top stores Top. Top then moves into dee's Dest: dee and cat read
        x.txt, and Mid, after one run."""
        team(box_api, db)
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-d", "Dest", "u-dee")
        box_api.collaborate("fold-d", "u-cat")
        box_api.add_folder("fold-top", "Top", "u-zed")
        box_api.add_folder("fold-mid", "Mid", "u-zed", parent="fold-top")
        box_api.add_file("x", "x.txt", "u-zed", parent="fold-mid")
        box_api.collaborate("x", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        box_api.add_file("y", "y.txt", "u-zed", parent="fold-top")
        item_event(box_api, "UPLOAD", "y")
        await connector.run_sync()
        assert {"fold-top", "x"} <= set(db.records) and "fold-mid" not in db.records
        for item_id in ("fold-top", "fold-mid", "x", "y"):
            box_api.items[item_id]["owner"] = "u-dee"
        box_api.items["fold-top"]["parent"] = "fold-d"
        item_event(box_api, "MOVE", "fold-top")

        await connector.run_sync()

        assert {"fold-top", "fold-mid", "x", "y"} <= db.readable(mail("u-dee")) & db.readable(mail("u-cat"))
        assert db.records["x"].parent_external_record_id == "fold-mid"
        assert differences(box_api, db, PEOPLE) == {}

    @pytest.mark.parametrize("status", [503, 404])
    async def test_a_listing_that_fails_partway_hands_nothing_over_and_is_retried(self, box_api, db, checkpoints, status) -> None:
        """Sub's listing fails (a 503 past the retries, or a 404 Box gives for good as the new owner is settling): nothing
        is written for the move, the mark stays, and the next run lists again. The graph's regroup is never used
        instead."""
        self.world(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        before = {k: (r.external_record_group_id, r.parent_external_record_id) for k, r in db.records.items()}
        self.move_team_to_dee(box_api)
        # The client retries a 503 (five tries in all); a 404 is answered once.
        box_api.fail("GET", "/2.0/folders/fold-s/items", status, times=5 if status == 503 else 1)

        await connector.run_sync()

        assert {k: (r.external_record_group_id, r.parent_external_record_id) for k, r in db.records.items()} == before
        assert not {"fold-t", "doc", "fold-s", "deep"} & db.readable(mail("u-dee"))
        assert pending(checkpoints) == ["item:fold-t"]

        await connector.run_sync()

        assert differences(box_api, db, PEOPLE) == {} and pending(checkpoints) == []

    @pytest.mark.parametrize("after_folder", [False, True], ids=["in the bottom-up pass", "after the folder is written"])
    async def test_a_write_that_fails_partway_is_finished_by_the_retry(
        self, box_api, db, checkpoints, monkeypatch, after_folder,
    ) -> None:
        """A store error part way through the regroup's writes (one record a batch): at its second write, or at the first
        write after the folder's. No stored record is left readable
        by neither owner or by both; the mark stays; the retry ends where an uninterrupted run ends, and running it
        again changes nothing. "After the folder is written" is the case where the folder reads as moved already, so
        the retry must see what under it is not (``moved``)."""
        self.world(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        # Added with no event: only the move's listing finds it, and it is written after the folder.
        box_api.add_file("new-1", "new.txt", "u-ann", parent="fold-s")
        self.move_team_to_dee(box_api)
        monkeypatch.setattr(box_events, "REWRITE_BATCH", 1)
        write, state = db.on_new_records, {"calls": 0, "folder": False, "failed": False}

        async def failing(batch: list) -> None:
            state["calls"] += 1
            due = state["folder"] if after_folder else state["calls"] == 2
            if due and not state["failed"]:
                state["failed"] = True
                raise RuntimeError("database unavailable")
            await write(batch)
            state["folder"] = state["folder"] or any(r.external_record_id == "fold-t" for r, _ in batch)

        db.on_new_records = failing
        await connector.run_sync()
        db.on_new_records = write
        assert state["failed"] and (db.records["fold-t"].external_record_group_id == "u-dee") is after_folder

        tree = ["fold-t", "doc", "fold-s", "deep"]
        for item_id in tree:
            owners = {u for u in ("u-ann", "u-dee") if item_id in db.readable(mail(u))}
            assert len(owners) == 1, (item_id, owners)
        assert pending(checkpoints) == ["item:fold-t"]

        await connector.run_sync()
        settled = {k: (r.external_record_group_id, r.parent_external_record_id) for k, r in db.records.items()}
        assert differences(box_api, db, PEOPLE) == {} and pending(checkpoints) == []
        assert "new-1" in db.readable(mail("u-dee"))
        item_event(box_api, "MOVE", "fold-t")
        await connector.run_sync()
        assert {k: (r.external_record_group_id, r.parent_external_record_id) for k, r in db.records.items()} == settled
        assert differences(box_api, db, PEOPLE) == {}

    async def test_a_move_within_the_owner_lists_nothing(self, box_api, db, checkpoints) -> None:
        """The bound above stands for a move within the owner: the folder's read and its collaborators', no listing."""
        self.world(box_api, db)
        box_api.add_folder("fold-o", "Other", "u-ann")
        connector = await synced(box_api, db, checkpoints)
        box_api.items["fold-t"]["parent"] = "fold-o"
        item_event(box_api, "MOVE", "fold-t")
        start = len(box_api.requests)

        await connector.run_sync()

        assert calls_since(box_api, start) == ["GET /2.0/folders/fold-t", "GET /2.0/folders/fold-t/collaborations"]


class TestTrashed:
    """An item its owner's read answers "trashed" for is gone. Box documents a plain 404 as "not found, or the user
    does not have access" (https://developer.box.com/reference/get-files-id/), so that alone deletes nothing."""

    async def test_a_change_to_an_item_its_owner_finds_in_the_trash_deletes_it(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("plan", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        box_api.trash("plan")
        item_event(box_api, "EDIT", "plan")                      # the DELETE itself is not served

        await connector.run_sync()

        assert "plan" not in db.records and "plan" not in db.readable(mail("u-bob"))

    async def test_a_file_trashed_inside_a_gap_is_deleted_by_the_gap_walk(self, box_api, db, checkpoints) -> None:
        """W11: plan.txt goes to the trash while the stream position is lost; the walk does not see it, its owner's read
        answers "trashed", and it is deleted, so bob no longer reads it."""
        team(box_api, db)
        box_api.collaborate("plan", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        box_api.trash("plan")
        box_api.rejected_positions.add(checkpoints.cursor()["cursor"])
        item_event(box_api, "DOWNLOAD", "doc")

        await connector.run_sync()

        assert "plan" not in db.records and differences(box_api, db, PEOPLE) == {}

    async def test_a_gap_walk_cut_short_still_deletes_what_its_owner_finds_trashed_when_it_resumes(
        self, box_api, db, checkpoints,
    ) -> None:
        """The gap walk stops at the budget; the next run resumes it (``walk-incomplete``), and it is still the gap's walk."""
        team(box_api, db)
        box_api.collaborate("plan", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        box_api.trash("plan")
        box_api.rejected_positions.add(checkpoints.cursor()["cursor"])
        item_event(box_api, "DOWNLOAD", "doc")
        connector._walk_budget = lambda: False

        await connector.run_sync()

        assert "plan" in db.records
        connector._walk_budget = lambda: True
        await connector.run_sync()
        assert "plan" not in db.records and differences(box_api, db, PEOPLE) == {}

    async def test_a_file_gone_with_a_plain_404_inside_a_gap_is_left_to_the_sweep(self, box_api, db, checkpoints) -> None:
        """No trash signal (purged, or no access): the sweep only rescues, and the record waits for the unlink."""
        team(box_api, db)
        box_api.collaborate("plan", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        box_api.items.pop("plan")
        box_api.collaborations.pop("plan")
        box_api.rejected_positions.add(checkpoints.cursor()["cursor"])
        item_event(box_api, "DOWNLOAD", "doc")

        await connector.run_sync()

        assert "plan" in db.records

    async def test_outside_a_gap_the_sweep_deletes_nothing(self, box_api, db, checkpoints) -> None:
        """The sweep's rule stands for every other walk: a platform full sync leaves a trashed record to its unlink."""
        team(box_api, db)
        box_api.collaborate("plan", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        box_api.trash("plan")
        deleted_before = list(db.deleted_records)
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert db.deleted_records == deleted_before


class TestRepairMarker:
    async def test_a_platform_full_syncs_prep_keeps_the_marker_and_deleting_the_connector_removes_it(
        self, box_api, db, checkpoints,
    ) -> None:
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        engine = next(k for k in checkpoints.sync_points if k.endswith("/records/walk_engine"))

        checkpoints.sync_points.clear()                         # the platform full sync's prep
        assert checkpoints.sync_points[engine]["repair_done"] is True

        await platform_full_sync(connector, checkpoints, db)
        before = walks(box_api)
        await connector.run_sync()

        assert checkpoints.sync_points[engine]["repair_done"] is True and walks(box_api) == before
        checkpoints.sync_points.wipe()
        assert engine not in checkpoints.sync_points

    async def test_losing_the_marker_costs_one_walk_and_changes_no_access(self, box_api, db, checkpoints) -> None:
        team(box_api, db)
        box_api.collaborate("plan", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        reads = {u: db.readable(mail(u)) for u in PEOPLE}
        del checkpoints.sync_points[next(k for k in checkpoints.sync_points if k.endswith("/records/walk_engine"))]
        before = walks(box_api)

        await connector.run_sync()

        assert walks(box_api) == before + 1 and {u: db.readable(mail(u)) for u in PEOPLE} == reads


class TestRemovalsUnderFaults:
    """A removal, provisional or confirmed, is never lost or held back by an unrelated fault; what narrows access goes
    first and what widens it waits."""

    @pytest.mark.parametrize("fault", ["remove_principal_grant", "get_user_by_source_id"])
    async def test_a_removal_survives_one_graph_fault_and_is_retried(self, box_api, db, checkpoints, fault) -> None:
        """bob's share of Team is removed; the graph fails once as the event is read (the removal's write, or the
        grantee's lookup, which raises instead of reading as "not held"), and Box answers 503 for Team for three runs.
        bob reads nothing of Team from the run after the fault on, and the removal is kept until it is applied."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        box_api.fail("GET", "/2.0/folders/fold-t", 503, times=15)
        db.failing.add(fault)

        await connector.run_sync()

        db.failing.discard(fault)
        marks = (checkpoints.kv.get(MARKS) or {}).get("marks") or []
        assert [m["revocations"] for m in marks if m["id"] == "fold-t"] == [[["USER", "u-bob"]]]
        while box_api.faults and box_api.faults[0].remaining:
            await connector.run_sync()
            assert not {"fold-t", "doc"} & db.readable(mail("u-bob"))
        await connector.run_sync()
        assert differences(box_api, db, PEOPLE) == {} and pending(checkpoints) == []

    async def test_a_removal_kept_through_a_delete_and_restore_on_one_page_is_retried(self, box_api, db, checkpoints) -> None:
        """bob's share of Team is removed while the graph refuses the removal; Team is then deleted and restored on the
        same page, and Box answers 503 for it. The restore's mark keeps the removal, so it is applied once the graph
        answers, even while Box still cannot be read."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        item_event(box_api, "DELETE", "fold-t")
        item_event(box_api, "UNDELETE", "fold-t")
        box_api.fail("GET", "/2.0/folders/fold-t", 503, times=15)
        db.failing.add("remove_principal_grant")

        await connector.run_sync()

        db.failing.discard("remove_principal_grant")
        marks = (checkpoints.kv.get(MARKS) or {}).get("marks") or []
        assert [(m["revocations"], m["narrowing"]) for m in marks if m["id"] == "fold-t"] == [([["USER", "u-bob"]], True)]
        await connector.run_sync()
        assert not {"fold-t", "doc"} & db.readable(mail("u-bob"))

    async def test_a_grantee_lookup_that_comes_back_empty_is_not_taken_as_done(self, box_api, db, checkpoints) -> None:
        """bob's share of Team is removed while the grantee lookup comes back empty and Box answers 503 for Team: the
        removal stays on its mark, and the next run, whose lookup finds bob, takes his read though Box still refuses."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        box_api.fail("GET", "/2.0/folders/fold-t", 503, times=15)
        db.answers_empty.add("get_user_by_source_id")

        await connector.run_sync()

        db.answers_empty.clear()
        marks = (checkpoints.kv.get(MARKS) or {}).get("marks") or []
        assert [m["revocations"] for m in marks if m["id"] == "fold-t"] == [[["USER", "u-bob"]]]
        await connector.run_sync()
        assert not {"fold-t", "doc"} & db.readable(mail("u-bob"))
        box_api.faults.clear()
        await connector.run_sync()
        assert differences(box_api, db, PEOPLE) == {} and pending(checkpoints) == []

    async def test_a_kept_removal_is_applied_while_a_walk_is_owed_and_box_refuses_the_app(
        self, box_api, db, checkpoints,
    ) -> None:
        """bob's share of Team is removed while the graph refuses the removal and Team (its collaborators too) answers
        503; then a gap walk is cut short by an unrelated folder, and Box refuses the app altogether, so no walk and no
        Box read can run. The kept removal is still applied in that run: it needs the graph alone."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        box_api.add_folder("fold-x", "Elsewhere", "u-dee")
        box_api.add_file("x", "x.txt", "u-dee", parent="fold-x")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        box_api.fail("GET", "/2.0/folders/fold-t", 503, times=10_000)
        box_api.fail("GET", "/2.0/folders/fold-t/collaborations", 503, times=10_000)
        db.failing.add("remove_principal_grant")
        await connector.run_sync()
        box_api.rejected_positions.add((v2(checkpoints) or {}).get("position") or checkpoints.cursor()["cursor"])
        item_event(box_api, "DOWNLOAD", "doc")
        box_api.fail("GET", "/2.0/folders/fold-x/items", 503, times=10_000)
        await connector.run_sync()                                  # the gap walk, cut short
        assert "fold-t" in db.readable(mail("u-bob")) and (v2(checkpoints) or {}).get("reasons")
        db.failing.discard("remove_principal_grant")
        box_api.refuse_tokens = True                                # every token held or issued is refused
        box_api.valid_tokens.clear()
        start = len(box_api.requests)

        with pytest.raises(ReconnectRequiredError):
            await connector.run_sync()

        assert not [r for r in box_api.requests[start:] if r.path.startswith("/2.0/folders/")]   # nothing read or walked
        assert not {"fold-t", "doc"} & db.readable(mail("u-bob"))
        assert {"fold-t", "doc"} <= db.readable(mail("u-ann"))
        box_api.refuse_tokens = False
        box_api.faults.clear()
        for _ in range(3):
            await connector.run_sync()
        assert differences(box_api, db, PEOPLE) == {}

    async def test_a_refused_removal_is_kept_though_box_answers_404_for_the_item(self, box_api, db, checkpoints) -> None:
        """bob's share of Team is removed while the graph refuses the removal for a whole run, and every identity reads
        Team as 404 (a read that settles without writing anything). The removal is not dropped with that read: the
        next run applies it."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        connector = await synced(box_api, db, checkpoints)
        uncollaborate(box_api, "fold-t", "u-bob")
        collab_event(box_api, "COLLABORATION_REMOVE", "fold-t", user="u-bob")
        box_api.fail("GET", "/2.0/folders/fold-t", 404, times=10_000)
        db.failing.add("remove_principal_grant")

        await connector.run_sync()

        db.failing.discard("remove_principal_grant")
        await connector.run_sync()
        assert not {"fold-t", "doc"} & db.readable(mail("u-bob"))

    @pytest.mark.parametrize("unrelated_fault_runs", [0, 1, 4])
    async def test_a_removal_during_an_owed_walk_is_applied_within_one_poll(
        self, box_api, db, checkpoints, unrelated_fault_runs,
    ) -> None:
        """A gap walk is cut short by dee's unrelated folder answering 503 for some runs; meanwhile bob's role on Team
        goes to uploader. bob loses read in the first run after the event, whatever the unrelated fault does."""
        team(box_api, db)
        box_api.collaborate("fold-t", "u-bob")
        box_api.add_folder("fold-x", "Elsewhere", "u-dee")
        box_api.add_file("x", "x.txt", "u-dee", parent="fold-x")
        connector = await synced(box_api, db, checkpoints)
        box_api.rejected_positions.add(checkpoints.cursor()["cursor"])
        item_event(box_api, "DOWNLOAD", "doc")
        box_api.fail("GET", "/2.0/folders/fold-x/items", 503, times=5 * (unrelated_fault_runs + 1))
        await connector.run_sync()                                  # the gap walk, cut short
        assert v2(checkpoints) is not None
        set_role(box_api, "fold-t", "u-bob", "uploader")
        collab_event(box_api, "COLLABORATION_ROLE_CHANGE", "fold-t", user="u-bob", role="Uploader")

        await connector.run_sync()

        assert not {"fold-t", "doc"} & db.readable(mail("u-bob"))
        for _ in range(unrelated_fault_runs + 1):
            await connector.run_sync()
        assert differences(box_api, db, PEOPLE) == {}

    async def test_a_move_across_owners_during_an_owed_walk_takes_the_old_owners_read(
        self, box_api, db, checkpoints,
    ) -> None:
        """Seed 300381's shape: while the walk is owed, Team moves into dee's Dest. ann reads nothing of it after the
        next run, though the walk is still not finished."""
        TestMoves().world(box_api, db)
        box_api.add_folder("fold-x", "Elsewhere", "u-dee")
        connector = await synced(box_api, db, checkpoints)
        box_api.rejected_positions.add(checkpoints.cursor()["cursor"])
        item_event(box_api, "DOWNLOAD", "doc")
        box_api.fail("GET", "/2.0/folders/fold-x/items", 503, times=10)
        await connector.run_sync()
        for item_id in ("fold-t", "doc", "fold-s", "deep"):
            box_api.items[item_id]["owner"] = "u-dee"
        box_api.items["fold-t"]["parent"] = "fold-d"
        item_event(box_api, "MOVE", "fold-t")

        await connector.run_sync()

        assert not {"fold-t", "doc", "fold-s", "deep"} & db.readable(mail("u-ann"))

    @pytest.mark.parametrize("pages", [1, 8])
    async def test_attempts_count_runs_not_pages(self, box_api, db, checkpoints, pages) -> None:
        """An access-only share of plan, its INVITE on the first of ``pages`` pages, plan's read failing for that run
        only: the mark is kept (one attempt), and applied once Box answers."""
        team(box_api, db)
        connector = await synced(box_api, db, checkpoints)
        box_api.page_cap["/2.0/events"] = 1
        box_api.collaborate("plan", "u-bob", access_only=True)
        collab_event(box_api, "COLLABORATION_INVITE", "plan", user="u-bob", role="Viewer")
        for _ in range(pages - 1):
            item_event(box_api, "EDIT", "doc")                  # pages the reconciler acts on
        box_api.fail("GET", "/2.0/files/plan", 503, times=5)

        await connector.run_sync()

        marks = (checkpoints.kv.get(MARKS) or {}).get("marks") or []
        assert [(m["id"], m["attempts"]) for m in marks] == [("plan", 1)]
        await connector.run_sync()
        assert "plan" in db.readable(mail("u-bob")) and pending(checkpoints) == []

    async def test_stuck_marks_are_read_once_a_run(self, box_api, db, checkpoints) -> None:
        """Ten narrowing marks stuck at 503 and thirty pages of events: each is read once in the run (the rate
        governor's tries of one read), not once a page."""
        team(box_api, db)
        for n in range(10):
            box_api.add_file(f"s-{n}", f"{n}.txt", "u-ann")
        connector = await synced(box_api, db, checkpoints)
        box_api.page_cap["/2.0/events"] = 1
        for n in range(10):
            item_event(box_api, "UNSHARE", f"s-{n}")
            box_api.fail("GET", f"/2.0/files/s-{n}", 503, times=10_000)
        for _ in range(20):
            item_event(box_api, "DOWNLOAD", "doc")
        start = len(box_api.requests)

        await connector.run_sync()

        reads = [r for r in box_api.requests[start:] if r.path.startswith("/2.0/files/s-")]
        tries = len(governor.SERVER_BACKOFF) + 1
        assert len(reads) == 10 * tries, len(reads)
        assert {r.path for r in reads} == {f"/2.0/files/s-{n}" for n in range(10)}


async def test_a_folder_read_through_a_colleague_is_owed_until_all_that_it_holds_was_read(box_api, db, checkpoints) -> None:
    """Box refused to list ann's folder as her, so bob, who has it too, is asked for what it holds. The month's calls end
    after the folder's own list: the folder in it was not read, so the work is kept for the next sync."""
    team(box_api, db)
    box_api.collaborate("fold-t", "u-bob")
    connector = await synced(box_api, db, checkpoints)
    box_api.refuse_content("terms_of_service_required", 400, as_user="u-ann")
    box_api.add_folder("fold-in", "Inner", "u-ann", parent="fold-t")
    box_api.add_file("deep", "deep.txt", "u-ann", parent="fold-in")
    marks = box_events.EventReconciler(connector)
    assert await marks.load()
    marks._add(box_events.Mark(
        "item", "fold-t", "folder", "u-ann", event_type=box_events.LISTING_REFUSED, restore=True, shared_with=["u-bob"],
    ))
    assert await marks.save()

    connector._walk_budget = lambda: "fold-in" not in db.records        # stored with its folder's list, before its own is asked for
    await run_may_fail(connector.run_sync())
    assert "fold-in" in db.records and "deep" not in db.records
    assert "item:fold-t" in pending(checkpoints)

    connector._walk_budget = None
    await run_may_fail(connector.run_sync())
    assert "deep" in db.records and "item:fold-t" not in pending(checkpoints)
