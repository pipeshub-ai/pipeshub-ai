"""What each enterprise event asks the reconciler for, on the payloads Box sent live.

``tests/fixtures/box_live/events.json`` is the simulator's sanitised recording of a live Box enterprise's
``admin_logs_streaming`` (2026-11-27; one example per type and shape, every id, name and login synthetic).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from app.connectors.sources.box.connector import BOX_EVENTS_ACTED_ON
from app.connectors.sources.box.events import Mark, classify

LIVE = json.loads((Path(__file__).parents[4] / "fixtures" / "box_live" / "events.json").read_text())["variants"]


def live(name: str) -> dict[str, Any]:
    return copy.deepcopy(LIVE[name]["example"])


def with_role(event: dict[str, Any], role: str) -> dict[str, Any]:
    event["additional_details"]["role"] = role
    return event


class TestLiveShapes:
    @pytest.mark.parametrize("name", sorted(n for n in LIVE if n.startswith("COLLABORATION_")))
    def test_a_collaboration_event_marks_its_item_for_a_collaborator_read(self, name) -> None:
        event = live(name)
        out = classify(event, live=True)
        source = event["source"]
        item_id = source.get("folder_id") or source.get("file_id")
        assert [(m.kind, m.id, m.acl) for m in out.marks] == [("item", item_id, True)]
        assert out.marks[0].item_type == ("folder" if "folder_id" in source else "file")
        assert out.marks[0].owner == source["owned_by"]["id"]

    @pytest.mark.parametrize("name", ["COLLABORATION_REMOVE/group-folder", "COLLABORATION_REMOVE/user-folder",
                                      "COLLABORATION_REMOVE/user-file"])
    def test_a_live_removal_revokes_its_grantee_on_read(self, name) -> None:
        event = live(name)
        out = classify(event, live=True)
        grantee = ("GROUP", event["source"]["group_id"]) if "group_id" in event["source"] else (
            "USER", event["source"]["user_id"])
        assert (out.revocation.principal_type, out.revocation.principal_id) == grantee
        assert out.marks[0].narrowing
        assert classify(event, live=False).revocation is None

    @pytest.mark.parametrize("name", ["COLLABORATION_ROLE_CHANGE/user-folder", "COLLABORATION_ROLE_CHANGE/group-folder"])
    @pytest.mark.parametrize("role, revokes", [("Uploader", True), ("uploader", True), ("Viewer Uploader", False),
                                               ("Previewer Uploader", False), ("Previewer", False), ("Editor", False)])
    def test_only_exactly_uploader_revokes_on_read_whatever_its_case(self, name, role, revokes) -> None:
        """Box logs "Uploader"; "viewer uploader" and "previewer uploader" still read."""
        out = classify(with_role(live(name), role), live=True)
        assert (out.revocation is not None) is revokes
        if "group_id" in live(name)["source"]:
            assert out.revocation is None or out.revocation.principal_type == "GROUP"   # source.group_id

    def test_a_group_grant_logs_accept_only_and_its_group_is_stored_first(self) -> None:
        out = classify(live("COLLABORATION_ACCEPT/group-folder"), live=True)
        assert out.marks[0].groups == [live("COLLABORATION_ACCEPT/group-folder")["source"]["group_id"]]
        assert out.revocation is None and not out.marks[0].narrowing

    def test_a_user_invite_links_the_grantee_and_an_uploader_invite_does_not(self) -> None:
        event = live("COLLABORATION_INVITE/user-folder")
        assert classify(event, live=True).marks[0].shared_with == [event["source"]["user_id"]]
        assert classify(with_role(event, "Uploader"), live=True).marks[0].shared_with == []

    @pytest.mark.parametrize("name", ["CHANGE_FOLDER_PERMISSION/group", "GROUP_REMOVE_ITEM/group"])
    def test_events_that_name_only_a_group_are_not_item_events(self, name) -> None:
        """their COLLABORATION_ROLE_CHANGE or _REMOVE names the item; the connector does not ask for them."""
        assert live(name)["event_type"] not in BOX_EVENTS_ACTED_ON
        assert [m.kind for m in classify(live(name), live=True).marks] == []

    @pytest.mark.parametrize("name", ["GROUP_ADD_USER/user", "GROUP_REMOVE_USER/user"])
    def test_a_membership_event_marks_its_group(self, name) -> None:
        event = live(name)
        out = classify(event, live=True)
        assert [(m.kind, m.id) for m in out.marks] == [("group", event["additional_details"]["group_id"])]
        assert out.marks[0].narrowing is (event["event_type"] == "GROUP_REMOVE_USER")
        assert out.joined == (event["source"]["id"] if event["event_type"] == "GROUP_ADD_USER" else None)

    @pytest.mark.parametrize("name", ["GROUP_CREATION/group", "GROUP_EDITED/group", "GROUP_DELETION/group"])
    def test_a_group_event_names_its_group_by_its_source(self, name) -> None:
        event = live(name)
        out = classify(event, live=True)
        # Live: {group_id, group_name}.
        assert [m.kind for m in out.marks] == ["group"] and out.marks[0].id == event["source"]["group_id"]

    def test_an_account_change_marks_the_account(self) -> None:
        event = live("EDIT_USER/user")
        out = classify(event, live=True)
        assert [(m.kind, m.id, m.narrowing) for m in out.marks] == [("user", event["source"]["id"], True)]

    @pytest.mark.parametrize("name", ["DELETE/file", "DELETE/folder", "DELETE/web_link"])
    def test_a_delete_is_applied_on_read(self, name) -> None:
        out = classify(live(name), live=True)
        assert out.deleted == live(name)["source"]["item_id"] and out.marks == []

    @pytest.mark.parametrize("name", sorted(n for n in LIVE if n.split("/")[0] in {
        "UPLOAD", "EDIT", "MOVE", "RENAME", "COPY", "UNDELETE", "SHARE", "UNSHARE", "ITEM_SHARED_UPDATE"}))
    def test_an_item_event_marks_its_item(self, name) -> None:
        event = live(name)
        out = classify(event, live=True)
        assert [(m.kind, m.id, m.item_type) for m in out.marks] == [
            ("item", event["source"]["item_id"], event["source"]["item_type"])]
        assert out.marks[0].owner == event["source"]["owned_by"]["id"]
        assert out.marks[0].narrowing is (event["event_type"] in {"MOVE", "UNSHARE", "ITEM_SHARED_UPDATE"})
        assert not out.marks[0].acl

    def test_every_recorded_type_acted_on_is_classified(self) -> None:
        for name, variant in LIVE.items():
            event = variant["example"]
            if event["event_type"] in BOX_EVENTS_ACTED_ON:
                out = classify(event, live=True)
                assert out.marks or out.deleted, name


class TestEndDates:
    @pytest.mark.parametrize("event_type", ["COLLABORATION_EXPIRATION", "UPDATE_COLLABORATION_EXPIRATION"])
    @pytest.mark.parametrize("grantee", ["user-folder", "group-folder"])
    def test_an_end_date_set_or_moved_owes_a_read_kept_until_made_and_takes_nothing_yet(self, event_type, grantee) -> None:
        """Box logs a date set ("Set collaborator expiration") or moved ("Extend collaborator expiration"), never the
        date passing: the read learns the date. The grantee still has access until then."""
        event = live(f"COLLABORATION_ROLE_CHANGE/{grantee}")
        event["event_type"] = event_type
        source = event["source"]

        out = classify(event, live=True)

        assert [(m.kind, m.id, m.acl, m.narrowing) for m in out.marks] == [("item", source["folder_id"], True, True)]
        assert out.marks[0].shared_with == [] and out.marks[0].unshared == []
        assert out.marks[0].groups == ([source["group_id"]] if "group_id" in source else [])
        assert out.revocation is None and out.left is None


class TestOlderShapes:
    def test_a_collaboration_object_source_is_read_too(self) -> None:
        """The user stream's shape, and the one older tests stage."""
        out = classify({"event_type": "COLLABORATION_REMOVE", "source": {
            "type": "collaboration", "id": "c-1", "item": {"type": "folder", "id": "d-1"},
            "accessible_by": {"type": "user", "id": "u-1", "login": "u1@example.test"}}}, live=True)
        assert (out.marks[0].id, out.marks[0].item_type, out.revocation.principal_id) == ("d-1", "folder", "u-1")

    def test_an_item_event_with_an_id_and_type_is_read_too(self) -> None:
        out = classify({"event_type": "UPLOAD", "source": {"type": "file", "id": "f-1"}}, live=True)
        assert (out.marks[0].id, out.marks[0].item_type) == ("f-1", "file")


class TestUnparsable:
    """A sharing or group event naming no item and no group is counted, never walked for; one naming an
    item reads that item."""

    @pytest.mark.parametrize("event", [
        {"event_type": "COLLABORATION_REMOVE", "source": {"type": "collaboration", "id": "c-1"}},
        {"event_type": "COLLABORATION_INVITE", "source": {}},
        {"event_type": "GROUP_EDITED", "source": {"type": "user", "id": "u-1"}},
    ])
    def test_one_that_names_nothing_is_unparsable(self, event) -> None:
        assert classify(event, live=True).unparsable

    def test_a_group_event_naming_only_an_item_reads_that_item(self) -> None:
        out = classify({"event_type": "GROUP_EDITED", "source": {"item_id": "d-1", "item_type": "folder"}}, live=True)
        assert [(m.kind, m.id, m.acl) for m in out.marks] == [("item", "d-1", True)] and not out.unparsable


class TestMarks:
    def test_a_later_mark_merges_into_a_kept_one(self) -> None:
        kept = Mark("item", "f-1", "file", owner="u-1", attempts=3, shared_with=["u-2"])
        later = classify({"event_type": "COLLABORATION_REMOVE", "source": {"file_id": "f-1", "user_id": "u-2",
                                                                          "owned_by": {"id": "u-9"}}}, live=True).marks[0]
        kept.merge(later)
        assert (kept.owner, kept.acl, kept.narrowing, kept.attempts, kept.shared_with) == ("u-9", True, True, 0, [])

    def test_a_later_grant_to_a_user_ends_the_removal_still_owed_for_them(self) -> None:
        kept = Mark("item", "f-1", "file", revocations=[["USER", "u-2"], ["USER", "u-3"], ["GROUP", "g-1"]])
        later = classify({"event_type": "COLLABORATION_ACCEPT", "source": {"file_id": "f-1", "user_id": "u-2",
                                                                          "owned_by": {"id": "u-9"}}}, live=True).marks[0]
        kept.merge(later)
        assert kept.revocations == [["USER", "u-3"], ["GROUP", "g-1"]]

    def test_an_invite_does_not_end_the_removal_still_owed(self) -> None:
        kept = Mark("item", "f-1", "file", revocations=[["USER", "u-2"]])
        later = classify({"event_type": "COLLABORATION_INVITE", "source": {"file_id": "f-1", "user_id": "u-2",
                                                                          "owned_by": {"id": "u-9"}}}, live=True).marks[0]
        assert later.shared_with == ["u-2"]
        kept.merge(later)
        assert kept.revocations == [["USER", "u-2"]], "a pending invite is not access"

    def test_a_replayed_accept_does_not_end_the_removal_still_owed(self) -> None:
        kept = Mark("item", "f-1", "file", revocations=[["USER", "u-2"]])
        later = classify({"event_type": "COLLABORATION_ACCEPT", "source": {"file_id": "f-1", "user_id": "u-2",
                                                                          "owned_by": {"id": "u-9"}}}, live=False).marks[0]
        kept.merge(later)
        assert kept.revocations == [["USER", "u-2"]], "history is not ordered against a live removal"

    def test_a_mark_round_trips_through_kv(self) -> None:
        mark = Mark("item", "f-1", "folder", "u-1", "u-2", acl=True, narrowing=True, replay=False,
                    event_type="MOVE", shared_with=["u-3"], groups=["g-1"], name="n", attempts=2, restore=True)
        assert Mark.from_value(json.loads(json.dumps(mark.as_value()))) == mark
