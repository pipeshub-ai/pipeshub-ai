"""The Box folder filter (``folder_ids``) and owner filter (``owner_ids``), on the owner-first walk and the event path.

Driven over the fake Box API with the real Box SDK underneath, like the other behaviour tests. Box IDs are numbers here,
as they are in Box: the filters take IDs or folder links and nothing else. What PipesHub lets a user read is the fake
database's model of the graph's access query (``FakeBoxRecordsDb.readable``). Stored records are removed only through
the shared removal helper (``folder_id_scope``), whose deletes ``FakeBoxRecordsDb.deleted_records`` records in order.
"""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    SERVICE_ACCOUNT_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ccg_config,
    ready_connector,
    run_incomplete,
)
from box_walk_worlds import WALK_KEY, platform_full_sync
from test_box_notices_behaviour import refuse_the_marks

from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
    SyncFilterKey,
)
from app.connectors.core.sync import sync_runner
from app.connectors.sources.box.connector import UNFOUND_RECHECK_MS, BoxConnector
from app.services.notification.types import NotificationSeverity, NotificationType

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.connectors.sources.box.scope import BoxScope

ALICE, BOB, CAROL, DAN = "11", "12", "13", "14"
NAMES = {ALICE: "alice", BOB: "bob", CAROL: "carol", DAN: "dan"}
DOCS, SUB, SPEC, PLAN, PRIV, SECRET, NOTES = "101", "102", "103", "104", "105", "106", "107"
MINE, TODO, PUB, FLYER = "201", "202", "301", "302"
ROOT = "0"                                         # Box's All Files
EVERYTHING = {DOCS, SUB, SPEC, PLAN, PRIV, SECRET, NOTES, MINE, TODO, PUB, FLYER}
UNDER_DOCS = {DOCS, SUB, SPEC, PLAN}
FOLDERS_MARK = f"/services/connectors/{CONNECTOR_ID}/folder_id_scope/folder_ids"
OWNERS_MARK = f"/services/connectors/{CONNECTOR_ID}/folder_id_scope/owner_ids"
OWNER_STATE_KEY = f"/services/connectors/{CONNECTOR_ID}/box/owner_scope_found"
SCOPE_HELD_ITEM = "box_scope_not_found"
# The reads of an item as its owner when two collaboration events on it come in one batch and that read is refused:
# the batch's own read of it as its owner, and the first collaborator's owner view (the second one's is not made).
OWNER_READS_FOR_ONE_FAILED_VIEW = 2


def login(user_id: str) -> str:
    return f"{NAMES[user_id]}@acme.test"


def people(api: FakeBoxApi, db: FakeBoxRecordsDb, *user_ids: str) -> None:
    for user_id in user_ids:
        if user_id not in api.users:
            api.add_user(user_id, login(user_id), NAMES[user_id].title())
        db.active_emails.add(login(user_id))


def company(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """alice owns Docs (shared with bob), holding Sub/spec.md and plan.txt; Private/secret.txt; notes.txt at her root.
    bob owns Mine/todo.txt. dan owns Public/flyer.pdf, shared with alice. carol owns nothing and sees nothing."""
    people(api, db, ALICE, BOB, CAROL, DAN)
    api.add_folder(DOCS, "Docs", ALICE)
    api.add_folder(SUB, "Sub", ALICE, parent=DOCS)
    api.add_file(SPEC, "spec.md", ALICE, parent=SUB)
    api.add_file(PLAN, "plan.txt", ALICE, parent=DOCS)
    api.add_folder(PRIV, "Private", ALICE)
    api.add_file(SECRET, "secret.txt", ALICE, parent=PRIV)
    api.add_file(NOTES, "notes.txt", ALICE)
    api.add_folder(MINE, "Mine", BOB)
    api.add_file(TODO, "todo.txt", BOB, parent=MINE)
    api.add_folder(PUB, "Public", DAN)
    api.add_file(FLYER, "flyer.pdf", DAN, parent=PUB)
    api.collaborate(DOCS, BOB)
    api.collaborate(PUB, ALICE)


def filters(**values: dict[str, Any]) -> dict[str, Any]:
    return {"sync": {"values": values}, "indexing": {"values": {}}}


def listed(operator: str, *values: str) -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": list(values)}


def set_filters(connector: BoxConnector, **values: dict[str, Any]) -> None:
    connector.config_service.config["filters"] = filters(**values)


async def scoped_connector(db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, **values: dict[str, Any]) -> BoxConnector:
    connector = await ready_connector(db, checkpoints, ccg_config(**filters(**values)) if values else None)
    connector.notify = AsyncMock()
    return connector


def reads(db: FakeBoxRecordsDb, user_id: str) -> set[str]:
    return db.readable(login(user_id))


def touched(api: FakeBoxApi, item_ids: set[str], since: int = 0) -> list[str]:
    """Box calls made on any of these items (reads, listings, collaborator lists)."""
    return [f"{r.method} {r.path}" for r in api.requests[since:] if set(r.path.split("/")) & item_ids]


def box_calls(api: FakeBoxApi, since: int = 0) -> int:
    return len([r for r in api.requests[since:] if r.path != "/oauth2/token"])


def deleted(db: FakeBoxRecordsDb, by_record_id: dict[str, str]) -> list[str]:
    """The external ids the store deleted, in order."""
    return [by_record_id[record_id] for record_id in db.deleted_records if record_id in by_record_id]


def record_ids(db: FakeBoxRecordsDb) -> dict[str, str]:
    return {r.id: external_id for external_id, r in db.records.items()}


def move(api: FakeBoxApi, item_id: str, parent: str, *, by: str = ALICE, owned_by: bool = True) -> None:
    """Box moves the item and logs the move, naming its owner unless ``owned_by`` is False."""
    api.items[item_id]["parent"] = parent
    source: dict[str, Any] = {"item_type": api.items[item_id]["type"], "item_id": item_id,
                              "item_name": api.items[item_id]["name"]}
    if owned_by:
        source["owned_by"] = {"type": "user", "id": api.items[item_id]["owner"]}
    api.add_event("MOVE", source, created_by={"type": "user", "id": by, "login": login(by)})


def upload(api: FakeBoxApi, item_id: str, name: str, owner: str, parent: str, *, folder: bool = False) -> None:
    if folder:
        api.add_folder(item_id, name, owner, parent=parent)
    else:
        api.add_file(item_id, name, owner, parent=parent)
    api.add_event(
        "UPLOAD",
        {"item_type": "folder" if folder else "file", "item_id": item_id, "item_name": name,
         "owned_by": {"type": "user", "id": owner}},
        created_by={"type": "user", "id": owner, "login": login(owner)},
    )


def invite(api: FakeBoxApi, item_id: str, grantee: str, *, by: str) -> str:
    collab_id = api.collaborate(item_id, grantee)
    api.add_event(
        "COLLABORATION_INVITE",
        {"type": "collaboration", "id": collab_id, "item": {"type": api.items[item_id]["type"], "id": item_id},
         "accessible_by": {"type": "user", "id": grantee, "login": login(grantee)}},
        created_by={"type": "user", "id": by, "login": login(by)},
    )
    return collab_id


def v2(checkpoints: FakeCheckpointStore) -> dict[str, Any] | None:
    return next((v for k, v in checkpoints.sync_points.items() if k.endswith("/records/event_stream_cursor_v2")), None)


def stream_position(checkpoints: FakeCheckpointStore) -> str | None:
    """Where the stream goes on from: v1's cursor, or, while marks that narrow access are pending, v2's position."""
    cursor = checkpoints.cursor()
    if cursor and cursor.get("cursor"):
        return str(cursor["cursor"])
    owed = v2(checkpoints) or {}
    reasons = owed.get("reasons") or []
    return str(owed["position"]) if owed.get("position") and set(reasons) <= {"v2-marks"} else None


def is_incremental(checkpoints: FakeCheckpointStore) -> bool:
    return stream_position(checkpoints) is not None


def pending(checkpoints: FakeCheckpointStore) -> list[str]:
    """The event path's marks kept in KV: what is owed a read on the next run."""
    marks = (checkpoints.kv.get(f"/services/connectors/{CONNECTOR_ID}/box/marks") or {}).get("marks") or []
    return sorted(f"{m['kind']}:{m['id']}" for m in marks)


async def reindex_batch(
    db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, connector: BoxConnector, external_ids: list[str],
) -> set[str]:
    """The reindex scope hook, in a process that never synced: the external ids of the records it keeps for the reindex."""
    import logging

    from app.connectors.services.event_service import _records_in_scope

    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"id": CONNECTOR_ID, "status": "IDLE"})
    fresh = await ready_connector(db, checkpoints, config_service=connector.config_service)
    records = [await db.get_record_by_external_id(CONNECTOR_ID, e) for e in external_ids]
    kept = await _records_in_scope(graph, fresh, CONNECTOR_ID, records, logging.getLogger("test.reindex"))
    return {r.external_record_id for r in kept}


def again_as_a_full_sync(checkpoints: FakeCheckpointStore) -> None:
    """The next run walks, as after a filter change, but no platform unlink follows it (that would delete what it did
    not see itself, hiding what the connector removed)."""
    checkpoints.sync_points.clear()


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform's one retry of an incomplete full sync is module state: each test starts owing none."""
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


class TestExcludedFolders:
    async def test_an_excluded_folder_and_everything_in_it_is_neither_read_nor_stored(self, box_api, db, checkpoints) -> None:
        """No listing, no collaborator read and no download of the excluded subtree; what is outside it is synced."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - UNDER_DOCS
        assert reads(db, ALICE) == {PRIV, SECRET, NOTES, PUB, FLYER}
        assert reads(db, BOB) == {MINE, TODO}
        assert touched(box_api, UNDER_DOCS) == []
        # An exclusion is Box's settled answer: the platform may unlink what the walk did not write.
        assert connector.full_sync_coverage().complete is True

    async def test_an_excluded_folder_inside_a_synced_one_is_listed_past(self, box_api, db, checkpoints) -> None:
        """Sub is met in Docs' listing: it is not written, listed or read, and Docs keeps plan.txt."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - {SUB, SPEC}
        assert reads(db, BOB) == {DOCS, PLAN, MINE, TODO}
        assert touched(box_api, {SUB, SPEC}) == []

    async def test_a_shared_folder_excluded_by_its_own_id_is_never_read(self, box_api, db, checkpoints) -> None:
        """carol sees Sub at her root. Its own ID settles it, so not even the owner's read that would place it is made."""
        company(box_api, db)
        box_api.collaborate(SUB, CAROL)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - {SUB, SPEC}
        assert reads(db, CAROL) == set()
        assert touched(box_api, {SUB, SPEC}) == []

    @pytest.mark.parametrize("value", [
        "https://app.box.com/folder/101", "app.box.com/folder/101?s=abc", "https://acme.app.box.com/folder/101/",
        " 101 ",
    ])
    async def test_a_folder_link_excludes_the_folder_it_names(self, box_api, db, checkpoints, value: str) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", value))

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - UNDER_DOCS

    async def test_calls_drop_by_the_excluded_subtree_and_what_is_outside_it_is_written_as_without_it(
        self, box_api, db, checkpoints,
    ) -> None:
        """The subtree costs its two listings and its four collaborator reads, no more and no less."""
        company(box_api, db)
        plain = await scoped_connector(db, checkpoints)
        await plain.run_sync()
        unfiltered = box_calls(box_api)
        before = {k: (r.parent_external_record_id, sorted(db.access(k))) for k, r in db.records.items()}
        start = len(box_api.requests)
        other_db, other_checkpoints = FakeBoxRecordsDb(), FakeCheckpointStore()
        people(box_api, other_db, ALICE, BOB, CAROL, DAN)
        scoped = await scoped_connector(other_db, other_checkpoints, folder_ids=listed("not_in", DOCS))

        await scoped.run_sync()

        assert unfiltered - box_calls(box_api, since=start) == 6
        after = {k: (r.parent_external_record_id, sorted(other_db.access(k))) for k, r in other_db.records.items()}
        assert after == {k: v for k, v in before.items() if k not in UNDER_DOCS}

    async def test_a_mistyped_exclusion_removes_nothing(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("not_in", "999999"))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == EVERYTHING
        assert db.deleted_records == []
        # Applied all the same: an exclusion needs nothing found.
        assert checkpoints.kv[FOLDERS_MARK] == {"applied": '{"exclude": true, "folders": ["999999"]}'}


    async def test_an_excluded_subtree_of_thirty_items_costs_no_call(self, box_api, db, checkpoints) -> None:
        people(box_api, db, ALICE, BOB)
        box_api.reports_has_collaborations = True
        box_api.add_folder("900", "Ex", ALICE)
        for n in range(10):
            box_api.add_folder(str(910 + n), f"d{n}", ALICE, parent="900")
            box_api.add_file(str(930 + n), f"x{n}.txt", ALICE, parent=str(910 + n))
            box_api.add_file(str(950 + n), f"y{n}.txt", ALICE, parent="900")
        box_api.collaborate("900", BOB)
        box_api.add_file("999", "keep.txt", ALICE)
        excluded = {"900", *(str(910 + n) for n in range(10)), *(str(930 + n) for n in range(10)),
                    *(str(950 + n) for n in range(10))}
        plain = await scoped_connector(db, checkpoints)
        await plain.run_sync()
        unfiltered = box_calls(box_api)
        other_db, other_checkpoints = FakeBoxRecordsDb(), FakeCheckpointStore()
        people(box_api, other_db, ALICE, BOB)
        start = len(box_api.requests)
        scoped = await scoped_connector(other_db, other_checkpoints, folder_ids=listed("not_in", "900"))

        await scoped.run_sync()

        assert touched(box_api, excluded, since=start) == []
        assert box_calls(box_api, since=start) < unfiltered
        assert set(other_db.records) == {"999"}


class TestSharesOutOfAnExcludedFolder:
    async def test_a_share_nested_in_an_excluded_folder_is_placed_by_its_owner_and_left_out(self, box_api, db, checkpoints) -> None:
        """carol sees Sub, and dan spec.md, at the top of their own trees, with a path that stops there. The owner's
        read (one each, as the walk makes for any nested share) places them inside Docs, so neither is stored."""
        company(box_api, db)
        box_api.collaborate(SUB, CAROL)
        box_api.collaborate(SPEC, DAN)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - UNDER_DOCS
        assert reads(db, CAROL) == set() and reads(db, DAN) == {PUB, FLYER}
        assert sorted(touched(box_api, UNDER_DOCS)) == ["GET /2.0/files/103", "GET /2.0/folders/102"]
        assert all(r.as_user == ALICE for r in box_api.requests if set(r.path.split("/")) & UNDER_DOCS)

    async def test_a_collaboration_event_on_an_item_in_an_excluded_folder_writes_nothing(self, box_api, db, checkpoints) -> None:
        """The grant is read as carol, whose path stops at Sub; the owner's view, read once, places it in Docs."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        collab_id = box_api.collaborate(SUB, CAROL)
        box_api.add_event(
            "COLLABORATION_INVITE",
            {"type": "collaboration", "id": collab_id, "item": {"type": "folder", "id": SUB},
             "accessible_by": {"type": "user", "id": CAROL, "login": login(CAROL)}},
            created_by={"type": "user", "id": ALICE, "login": login(ALICE)},
        )

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - UNDER_DOCS
        assert reads(db, CAROL) == set()
        assert [r.path for r in box_api.calls("GET", f"/2.0/folders/{SUB}/items")] == []


FOLDERS_TOLD = f"/services/connectors/{CONNECTOR_ID}/box/folder_filter_not_found"
INNER, DEEP, LOOSE = "108", "109", "110"


def nested(api: FakeBoxApi) -> None:
    """Sub also holds Inner (deep.txt) and loose.txt."""
    api.add_folder(INNER, "Inner", ALICE, parent=SUB)
    api.add_file(DEEP, "deep.txt", ALICE, parent=INNER)
    api.add_file(LOOSE, "loose.txt", ALICE, parent=SUB)


def folder_notices(connector: BoxConnector) -> list[str]:
    return [c.kwargs["message"] for c in connector.notify.await_args_list
            if "folder filter" in c.kwargs.get("title", "")]


async def included(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, *folders: str,
) -> BoxConnector:
    """The company synced with no filter, then In on ``folders`` applied by a full sync."""
    company(box_api, db)
    connector = await scoped_connector(db, checkpoints)
    await connector.run_sync()
    set_filters(connector, folder_ids=listed("in", *folders))
    again_as_a_full_sync(checkpoints)
    await connector.run_sync()
    return connector


class TestIncludeByFolder:
    """In syncs only the chosen folders, with what is in them, and the folders above them (for their access)."""

    def test_include_is_offered_and_saved(self) -> None:
        fields = BoxConnector._connector_metadata["config"]["filters"]["sync"]["schema"]["fields"]
        field = next(f for f in fields if f["name"] == "folder_ids")

        # No default operator: an empty list filter with one shows as set in the UI (test_box_governor.py).
        assert sorted(field["operators"]) == ["in", "not_in"] and not field.get("defaultOperator")
        assert "not available" not in field["description"]
        assert BoxConnector.sync_filter_problems({"folder_ids": listed("in", SUB)}) == []

    async def test_only_the_chosen_folder_and_the_folders_above_it_stay(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB)

        assert set(db.records) == {DOCS, SUB, SPEC}
        # Docs is kept for its access (bob's collaboration reaches Sub through it); its other file is not.
        assert reads(db, BOB) == {DOCS, SUB, SPEC} and reads(db, ALICE) == {DOCS, SUB, SPEC}
        assert checkpoints.kv[FOLDERS_MARK] == {"applied": '{"exclude": false, "folders": ["102"]}'}
        assert folder_notices(connector) == []

    async def test_a_new_walk_under_include_reads_nothing_outside_the_path_to_the_chosen_folder(
        self, box_api, db, checkpoints,
    ) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        again_as_a_full_sync(checkpoints)
        start = len(box_api.requests)

        await connector.run_sync()

        assert set(db.records) == {DOCS, SUB, SPEC}
        assert touched(box_api, {PRIV, SECRET, MINE, TODO, PUB, FLYER}, since=start) == []

    async def test_a_file_moved_into_the_chosen_folder_is_written_and_one_moved_out_is_removed(
        self, box_api, db, checkpoints,
    ) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        upload(box_api, "120", "draft.txt", ALICE, PRIV)
        await connector.run_sync()
        assert "120" not in db.records

        move(box_api, "120", SUB)
        move(box_api, SPEC, PRIV)
        await connector.run_sync()

        assert set(db.records) == {DOCS, SUB, "120"}
        assert reads(db, BOB) == {DOCS, SUB, "120"}

    async def test_a_renamed_chosen_folder_stays_chosen(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        box_api.items[SUB]["name"] = "Specs"
        box_api.add_event("RENAME", {"item_type": "folder", "item_id": SUB, "item_name": "Specs",
                                     "owned_by": {"type": "user", "id": ALICE}},
                          created_by={"type": "user", "id": ALICE, "login": login(ALICE)})

        await connector.run_sync()
        assert set(db.records) == {DOCS, SUB, SPEC}
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == {DOCS, SUB, SPEC} and db.records[SUB].record_name == "Specs"

    async def test_the_chosen_folder_moved_elsewhere_takes_its_new_parents_and_leaves_the_old_ones(
        self, box_api, db, checkpoints,
    ) -> None:
        """Sub moves into Private. Private is above it now: written in the same run, so access granted on it reaches
        Sub. Docs, above it no more, goes with the next walk (no event names it)."""
        connector = await included(box_api, db, checkpoints, SUB)
        move(box_api, SUB, PRIV)
        await connector.run_sync()
        assert {PRIV, SUB, SPEC} <= set(db.records) and SECRET not in db.records
        assert db.records[SUB].parent_external_record_id == PRIV
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == {PRIV, SUB, SPEC}

    async def test_nested_chosen_folders_keep_both(self, box_api, db, checkpoints) -> None:
        nested(box_api)
        connector = await included(box_api, db, checkpoints, DOCS, INNER)

        assert set(db.records) == UNDER_DOCS | {INNER, DEEP, LOOSE}
        assert folder_notices(connector) == []

    async def test_a_folder_moved_out_of_a_chosen_one_keeps_only_the_path_to_the_chosen_folder_in_it(
        self, box_api, db, checkpoints,
    ) -> None:
        """A folder kept only for a chosen folder in it, moved out of a chosen one. In [Docs, Inner], Inner inside Sub inside Docs. Sub moves into Private: it stays, as
        it holds Inner, but spec.md and loose.txt were in scope only through Docs and go."""
        nested(box_api)
        connector = await included(box_api, db, checkpoints, DOCS, INNER)
        move(box_api, SUB, PRIV)

        await connector.run_sync()

        # Private is above Inner now: kept for its access, its own file not.
        assert set(db.records) == {DOCS, PLAN, PRIV, SUB, INNER, DEEP}
        assert reads(db, BOB) == {DOCS, PLAN}
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == {DOCS, PLAN, PRIV, SUB, INNER, DEEP}

    async def test_a_chosen_folder_deleted_holds_the_filter_and_tells_the_admin_once(
        self, box_api, db, checkpoints,
    ) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        below = [SUB, SPEC]
        box_api.trash(SUB)
        for gone in below:
            # Box logs a DELETE for each item of a deleted tree.
            box_api.add_event("DELETE", {"item_type": "folder" if gone == SUB else "file", "item_id": gone,
                                         "item_name": gone, "parent": {"type": "folder", "id": DOCS if gone == SUB else SUB},
                                         "owned_by": {"type": "user", "id": ALICE}},
                              created_by={"type": "user", "id": ALICE, "login": login(ALICE)})

        await connector.run_sync()
        await connector.run_sync()

        assert not {SUB, SPEC} & set(db.records) and DOCS in db.records
        [notice] = folder_notices(connector)
        assert "entry 1 of the folder filter were not found" in notice
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [SUB], "left_out": []}
        assert FOLDERS_MARK not in checkpoints.kv or checkpoints.kv[FOLDERS_MARK] == {"applied": None}


class TestIncludeByFolderHeld:
    """A chosen folder not found holds the filter (D-3): nothing removed, nothing new outside written."""

    async def test_a_mistyped_folder_removes_nothing_and_writes_nothing_new_outside(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", SUB, "999"))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == EVERYTHING and db.deleted_records == []
        upload(box_api, "120", "draft.txt", ALICE, PRIV)
        upload(box_api, "121", "draft2.txt", ALICE, SUB)
        box_api.items[SECRET]["name"] = "secret-2.txt"
        box_api.add_event("RENAME", {"item_type": "file", "item_id": SECRET, "item_name": "secret-2.txt",
                                     "owned_by": {"type": "user", "id": ALICE}},
                          created_by={"type": "user", "id": ALICE, "login": login(ALICE)})

        await connector.run_sync()

        assert set(db.records) == EVERYTHING | {"121"} and db.deleted_records == []
        assert db.records[SECRET].record_name == "secret-2.txt"
        [notice] = folder_notices(connector)
        assert "entry 2 of the folder filter were not found" in notice

    async def test_a_chosen_folder_never_synced_is_found_after_the_walk_that_wrote_it(
        self, box_api, db, checkpoints,
    ) -> None:
        """In from the first run: Sub is not stored, so the first walk holds (it writes Sub and what is in it, nothing
        else). That walk wrote Sub, so the run finds it afterwards: it writes Docs above it and the filter applies in
        the same run, with no "not found" warning for a folder that exists."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("in", SUB))

        await connector.run_sync()

        assert set(db.records) == {DOCS, SUB, SPEC}
        assert reads(db, BOB) == {DOCS, SUB, SPEC}
        assert checkpoints.kv[FOLDERS_MARK] == {"applied": '{"exclude": false, "folders": ["102"]}'}
        assert folder_notices(connector) == []

        await connector.run_sync()

        assert set(db.records) == {DOCS, SUB, SPEC} and db.deleted_records == []

    async def test_the_folders_above_a_chosen_folder_found_are_written_while_another_is_still_missing(
        self, box_api, db, checkpoints,
    ) -> None:
        """In [Sub, 999] from the first run: the walk holds and writes Sub, not Docs above it. Sub is found after the
        walk, so Docs is written in the same run (bob reaches Sub through it); 999 still holds the removal."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("in", SUB, "999"))

        await connector.run_sync()

        assert {DOCS, SUB, SPEC} <= set(db.records) and db.deleted_records == []
        assert reads(db, BOB) == {DOCS, SUB, SPEC}
        assert FOLDERS_MARK not in checkpoints.kv or checkpoints.kv[FOLDERS_MARK] == {"applied": None}
        [notice] = folder_notices(connector)
        assert "entry 2 of the folder filter were not found" in notice

    async def test_a_chosen_folder_its_owner_cannot_read_is_not_found(self, box_api, db, checkpoints) -> None:
        """Not readable as its owner when the run begins, nor when it looks again after its walk."""
        connector = await included(box_api, db, checkpoints, SUB)
        box_api.fail("GET", f"/2.0/folders/{SUB}", 404, times=2, as_user=ALICE)
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert {DOCS, SUB, SPEC} <= set(db.records) and len(folder_notices(connector)) == 1
        # Its owner is an active PipesHub user, so it is not found, never a folder waiting for its owner.
        assert SCOPE_HELD_ITEM in [i.code for i in connector.last_action_items or []]
        assert not [c for c in connector.notify.await_args_list if "sign in to PipesHub" in c.kwargs.get("title", "")]


EVE, PROJ, README = "20", "400", "401"
NEW, APP_FOLDER = "410", "420"
OWNER_HINTS = f"/services/connectors/{CONNECTOR_ID}/box/folder_filter_owners"
UNFOUND = f"/services/connectors/{CONNECTOR_ID}/box/folder_filter_unfound"


def pending_notices(connector: BoxConnector) -> list[Any]:
    """The soft notes on chosen folders waiting for their owner to sign in to PipesHub (the notify calls)."""
    return [c.kwargs for c in connector.notify.await_args_list if "sign in to PipesHub" in c.kwargs.get("title", "")]


def item_codes(connector: BoxConnector) -> list[str]:
    return [i.code for i in connector.last_action_items or []]


async def eve_picked(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, *extra_folders: str,
    hint: bool = False, browsed: bool = False, pasted: bool = False, others: Sequence[str] = (),
    shared_with: str | None = None,
) -> BoxConnector:
    """eve is an active Box user who has not signed in to PipesHub (her email is no active PipesHub user), so no full
    sync walks her. She owns Proj/readme.md. The company is synced with no filter, then In on Proj (plus
    ``extra_folders``) is applied by a full sync. Picked with no owner kept (a pick from before the folder browser kept
    them), Proj leaves no owner hint; with ``browsed``, the folder browser listed it from eve's All Files and kept her
    as its owner (``remember_browsed_owners``); with ``hint``, the owner hint a typed ID or path leaves
    (``remember_picked_owner``); with ``pasted``, Proj's ID was pasted in the folder picker, which found it only as eve
    and kept her as an owner hint. ``others``: more Box users who have not signed in to PipesHub either.
    ``shared_with``: a user eve shares Proj with once it is picked, before the full sync that applies the filter."""
    company(box_api, db)
    box_api.add_user(EVE, "eve@acme.test", "Eve")
    for other in others:
        box_api.add_user(other, f"u{other}@acme.test", f"U{other}")
    box_api.add_folder(PROJ, "Proj", EVE)
    box_api.add_file(README, "readme.md", EVE, parent=PROJ)
    connector = await scoped_connector(db, checkpoints)
    await connector.run_sync()
    if browsed:
        listing = await connector.get_filter_options(SyncFilterKey.FOLDER_IDS.value, limit=200)
        assert PROJ in [o.id for o in listing.options]
    if pasted:
        typed = await connector.get_filter_options(SyncFilterKey.FOLDER_IDS.value, search=PROJ)
        assert [o.id for o in typed.options] == [PROJ]
        assert checkpoints.kv[OWNER_HINTS]["owners"] == {PROJ: EVE}
    if shared_with:
        box_api.collaborate(PROJ, shared_with)
    set_filters(connector, folder_ids=listed("in", PROJ, *extra_folders))
    again_as_a_full_sync(checkpoints)
    if hint:
        await connector.remember_picked_owner(PROJ, EVE)
    connector.notify = AsyncMock()
    await connector.run_sync()
    return connector


def proj_reads(box_api: FakeBoxApi) -> list[str | None]:
    return [r.as_user for r in box_api.calls("GET", f"/2.0/folders/{PROJ}")]


def held_when_walked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """The folders held for their owner when each full sync's walk ends (``_chosen_pending_owners``), as the look after
    the walk begins; a run that found every chosen folder when it began has no such look."""
    held: list[dict[str, str]] = []
    located_after_walk = BoxConnector._located_after_walk

    async def noting(connector: BoxConnector) -> BoxScope:
        held.append(dict(connector._chosen_pending_owners))
        return await located_after_walk(connector)

    monkeypatch.setattr(BoxConnector, "_located_after_walk", noting)
    return held


class TestIncludeByFolderPendingOwner:
    """A chosen folder whose owner has not signed in to PipesHub yet. It exists, but no walk reads its owner, so nothing
    in it syncs until they sign in to PipesHub and the walk reads them. The admin gets a soft note, never "were not
    found". Not stored, it is not found, however its owner was learned (an owner hint a typed ID or path left, the
    folder browser, a look among the users no walk reads): the folder filter holds and removes nothing until the owner
    signs in. Stored by an earlier walk, it is found and the filter applies."""

    @pytest.mark.parametrize("pasted", [False, True], ids=["owner_hint", "id_pasted_in_the_picker"])
    async def test_with_an_owner_hint_it_holds_the_filter_from_the_start_and_keeps_the_hint(
        self, box_api, db, checkpoints, monkeypatch, pasted,
    ) -> None:
        """An owner hint names eve: one a typed ID or path left, or the picker's, which found Proj's pasted ID only as
        eve. No walk writes Proj all the same, so it is held when the run begins: nothing is removed, and the admin gets
        the soft note saying the filter removes nothing. The hint stays as it was."""
        held = held_when_walked(monkeypatch)

        connector = await eve_picked(box_api, db, checkpoints, hint=not pasted, pasted=pasted)

        assert held == [{PROJ: "eve@acme.test"}]
        assert set(db.records) == EVERYTHING and db.deleted_records == []
        assert FOLDERS_MARK not in checkpoints.kv or checkpoints.kv[FOLDERS_MARK] == {"applied": None}
        assert folder_notices(connector) == [] and SCOPE_HELD_ITEM not in item_codes(connector)
        [note] = pending_notices(connector)
        assert note["severity"] is NotificationSeverity.INFO and note["type"] is NotificationType.CONNECTOR_INFO
        assert "eve@acme.test" in note["message"] and "sign in to PipesHub" in note["message"]
        assert "removes nothing" in note["message"] and "No action is needed" not in note["message"]
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [], "left_out": [], "pending": [PROJ]}
        assert checkpoints.kv[OWNER_HINTS]["owners"] == {PROJ: EVE}

    async def test_with_an_owner_hint_found_only_after_the_walk_it_still_holds(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """Box does not find Proj when the run reads it as eve at the start (a plain 404), so it is not found then; the
        read after the walk finds it as eve. She has not signed in to PipesHub, so it is held all the same."""
        box_api.fail("GET", f"/2.0/folders/{PROJ}", 404, as_user=EVE, code="not_found")
        held = held_when_walked(monkeypatch)

        connector = await eve_picked(box_api, db, checkpoints, hint=True)

        assert held == [{}]  # not found when the run began, and not held for eve then
        assert set(db.records) == EVERYTHING and db.deleted_records == []
        assert FOLDERS_MARK not in checkpoints.kv or checkpoints.kv[FOLDERS_MARK] == {"applied": None}
        assert folder_notices(connector) == [] and SCOPE_HELD_ITEM not in item_codes(connector)
        [note] = pending_notices(connector)
        assert "eve@acme.test" in note["message"] and "removes nothing" in note["message"]
        assert connector._chosen_pending_owners == {PROJ: "eve@acme.test"}
        assert checkpoints.kv[OWNER_HINTS]["owners"] == {PROJ: EVE}

    async def test_with_an_owner_hint_naming_a_pipeshub_user_it_is_found_when_the_run_begins(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """alice makes New after the last sync, so it is not stored; an owner hint names her. She has signed in to
        PipesHub, so New is found when the run begins and the filter applies: the walk writes New, and what is outside
        it goes."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_folder(NEW, "New", ALICE)
        set_filters(connector, folder_ids=listed("in", NEW))
        again_as_a_full_sync(checkpoints)
        await connector.remember_picked_owner(NEW, ALICE)
        held = held_when_walked(monkeypatch)
        connector.notify = AsyncMock()

        await connector.run_sync()

        assert held == []
        assert checkpoints.kv[FOLDERS_MARK] == {"applied": '{"exclude": false, "folders": ["410"]}'}
        assert set(db.records) == {NEW}
        assert pending_notices(connector) == [] and folder_notices(connector) == []

    async def test_stored_by_an_earlier_walk_it_is_found_after_its_owner_leaves_pipeshub(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """eve was a PipesHub user, so a walk stored Proj; she has left PipesHub since. Proj is found through its stored
        record when the run begins, as before: the filter applies and what is outside Proj goes. The note says no action
        is needed."""
        company(box_api, db)
        box_api.add_user(EVE, "eve@acme.test", "Eve")
        db.active_emails.add("eve@acme.test")
        box_api.add_folder(PROJ, "Proj", EVE)
        box_api.add_file(README, "readme.md", EVE, parent=PROJ)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        assert {PROJ, README} <= set(db.records)
        db.active_emails.discard("eve@acme.test")
        set_filters(connector, folder_ids=listed("in", PROJ))
        again_as_a_full_sync(checkpoints)
        held = held_when_walked(monkeypatch)
        connector.notify = AsyncMock()

        await connector.run_sync()

        assert held == []
        assert checkpoints.kv[FOLDERS_MARK] == {"applied": '{"exclude": false, "folders": ["400"]}'}
        assert PROJ in db.records and set(db.records) <= {PROJ, README}
        [note] = pending_notices(connector)
        assert "eve@acme.test" in note["message"] and "No action is needed" in note["message"]

    async def test_its_record_in_the_trash_is_not_stored_content_so_it_holds(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """A walk stored Proj while eve was a PipesHub user, and its record is in the trash now; she has left PipesHub.
        A record in the trash is not stored content, so Proj read as her is held, as one never stored."""
        company(box_api, db)
        box_api.add_user(EVE, "eve@acme.test", "Eve")
        db.active_emails.add("eve@acme.test")
        box_api.add_folder(PROJ, "Proj", EVE)
        box_api.add_file(README, "readme.md", EVE, parent=PROJ)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        db.records[PROJ].is_deleted = True
        db.active_emails.discard("eve@acme.test")
        stored = set(db.records)
        set_filters(connector, folder_ids=listed("in", PROJ))
        again_as_a_full_sync(checkpoints)
        held = held_when_walked(monkeypatch)
        connector.notify = AsyncMock()

        await connector.run_sync()

        assert held == [{PROJ: "eve@acme.test"}]
        assert set(db.records) == stored and db.deleted_records == []
        assert FOLDERS_MARK not in checkpoints.kv or checkpoints.kv[FOLDERS_MARK] == {"applied": None}
        [note] = pending_notices(connector)
        assert "removes nothing" in note["message"]

    async def test_with_an_owner_hint_it_holds_while_the_pipeshub_users_cannot_be_read(
        self, box_api, db, checkpoints,
    ) -> None:
        """An owner hint names eve; a run that cannot read the active PipesHub users holds Proj for her too, and tells
        nothing either way: what was told stands."""
        connector = await eve_picked(box_api, db, checkpoints, hint=True)
        connector.notify = AsyncMock()

        db.fail_active_users = True
        await connector.run_sync()

        assert connector._scope.folders.missing == {PROJ}
        assert connector._chosen_pending_owners == {PROJ: "eve@acme.test"} and connector._chosen_pending_unknown
        assert pending_notices(connector) == [] and folder_notices(connector) == []
        assert checkpoints.kv[FOLDERS_TOLD]["pending"] == [PROJ]
        assert set(db.records) == EVERYTHING and db.deleted_records == []
        assert checkpoints.kv[OWNER_HINTS]["owners"] == {PROJ: EVE}

    async def test_a_folder_of_the_service_account_is_held_as_not_found_never_as_waiting_for_it(
        self, box_api, db, checkpoints,
    ) -> None:
        """An owner hint names the app's service account as the owner of a folder no walk writes. It never signs in to
        PipesHub, so the folder does not wait for it: it is held as not found."""
        company(box_api, db)
        box_api.add_folder(APP_FOLDER, "App", SERVICE_ACCOUNT_ID)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", APP_FOLDER))
        again_as_a_full_sync(checkpoints)
        await connector.remember_picked_owner(APP_FOLDER, SERVICE_ACCOUNT_ID)
        connector.notify = AsyncMock()

        await connector.run_sync()

        [notice] = folder_notices(connector)
        assert "entry 1 of the folder filter were not found" in notice
        assert pending_notices(connector) == [] and SCOPE_HELD_ITEM in item_codes(connector)
        assert connector._chosen_pending_owners == {}
        assert set(db.records) == EVERYTHING and db.deleted_records == []

    @pytest.mark.parametrize("browsed", [False, True], ids=["no_owner_kept", "picked_from_the_browser"])
    async def test_with_no_owner_hint_it_holds_the_filter_and_is_told_as_a_soft_note(
        self, box_api, db, checkpoints, browsed,
    ) -> None:
        """No walk writes Proj, so it is not found: nothing is removed, as for any folder not found. While it is the
        only folder not found, the admin gets the soft note, saying what the filter does meanwhile, and neither the
        "were not found" notice nor the card's item."""
        connector = await eve_picked(box_api, db, checkpoints, browsed=browsed)

        assert set(db.records) == EVERYTHING and db.deleted_records == []
        assert FOLDERS_MARK not in checkpoints.kv or checkpoints.kv[FOLDERS_MARK] == {"applied": None}
        assert folder_notices(connector) == [] and SCOPE_HELD_ITEM not in item_codes(connector)
        [note] = pending_notices(connector)
        assert note["severity"] is NotificationSeverity.INFO and note["type"] is NotificationType.CONNECTOR_INFO
        assert "eve@acme.test" in note["message"] and "sign in to PipesHub" in note["message"]
        assert "removes nothing" in note["message"] and "No action is needed" not in note["message"]
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [], "left_out": [], "pending": [PROJ]}
        # Her as its owner is kept, but not as an owner hint, which would find it on the next run.
        assert PROJ not in (checkpoints.kv.get(OWNER_HINTS) or {}).get("owners", {})
        assert (await connector._read_browsed_owners())[PROJ] == EVE

    async def test_it_holds_on_later_runs_and_is_read_as_its_owner_alone(self, box_api, db, checkpoints) -> None:
        """The look among the users no walk reads found eve as Proj's owner: an incremental run and the next full sync
        read Proj as her alone, keep holding, and tell nothing again."""
        others = [str(n) for n in range(30, 38)]
        connector = await eve_picked(box_api, db, checkpoints, others=others)
        assert set(proj_reads(box_api)) > {EVE}  # the first run looked as each of them
        connector.notify = AsyncMock()
        before = len(proj_reads(box_api))

        await connector.run_sync()
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert set(proj_reads(box_api)[before:]) == {EVE}
        assert set(db.records) == EVERYTHING and db.deleted_records == []
        assert pending_notices(connector) == [] and folder_notices(connector) == []
        assert SCOPE_HELD_ITEM not in item_codes(connector)

    async def test_its_owner_not_kept_it_still_holds_on_later_runs_and_is_never_told_as_not_found(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """The full sync's look among the users no walk reads finds eve as Proj's owner, but keeping her fails. An
        incremental run, which does not look, keeps Proj as waiting for her, not as a folder not found; the next full
        sync looks again and keeps her."""
        save = checkpoints.update_sync_point

        async def refusing_owners(key: str, data: dict[str, Any]) -> None:
            if key.endswith(BoxConnector.BROWSED_OWNERS_KEY):
                raise RuntimeError("store down")
            await save(key, data)

        with monkeypatch.context() as patch:  # only this patch: the fixtures' own stay for the runs after
            patch.setattr(checkpoints, "update_sync_point", refusing_owners)
            connector = await eve_picked(box_api, db, checkpoints)
            assert len(pending_notices(connector)) == 1 and EVE not in (await connector._read_browsed_owners()).values()
        connector.notify = AsyncMock()

        await connector.run_sync()

        assert folder_notices(connector) == [] and pending_notices(connector) == []
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [], "left_out": [], "pending": [PROJ]}
        assert set(db.records) == EVERYTHING and db.deleted_records == []

        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert folder_notices(connector) == [] and pending_notices(connector) == []
        assert SCOPE_HELD_ITEM not in item_codes(connector)
        assert (await connector._read_browsed_owners())[PROJ] == EVE

    async def test_trashed_while_it_waits_it_is_told_as_not_found_on_the_next_run(self, box_api, db, checkpoints) -> None:
        """Proj waits for eve, kept as its owner, and she trashes it. The next incremental run reads it as her and Box
        says it is in the trash, a settled answer: it is told as not found, no longer as waiting for her."""
        connector = await eve_picked(box_api, db, checkpoints, browsed=True)
        box_api.trash(PROJ)
        connector.notify = AsyncMock()

        await connector.run_sync()

        [notice] = folder_notices(connector)
        assert "entry 1 of the folder filter were not found" in notice
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [PROJ], "left_out": [], "pending": []}
        assert db.deleted_records == []

    async def test_trashed_after_the_run_began_waiting_it_is_told_as_not_found(self, box_api, db, checkpoints) -> None:
        """Proj waits for eve when the run begins; she shares it with alice, whose walk meets it at her root and learns
        eve owns it, then trashes it before the run reads it again as her. Box says it is in the trash, a settled answer:
        it is told as not found that run, no longer as waiting for her."""
        connector = await eve_picked(box_api, db, checkpoints, browsed=True)
        box_api.collaborate(PROJ, ALICE)
        again_as_a_full_sync(checkpoints)
        located_after_walk = connector._located_after_walk

        async def trashed_after_the_walk() -> BoxScope:
            assert PROJ in connector._chosen_pending_owners  # held for eve when the run began
            box_api.trash(PROJ)
            return await located_after_walk()

        connector._located_after_walk = trashed_after_the_walk
        connector.notify = AsyncMock()

        await connector.run_sync()

        [notice] = folder_notices(connector)
        assert "entry 1 of the folder filter were not found" in notice
        assert pending_notices(connector) == []
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [PROJ], "left_out": [], "pending": []}

    async def test_found_by_the_walk_after_it_was_held_the_note_says_no_action_is_needed(
        self, box_api, db, checkpoints,
    ) -> None:
        """Picked from eve's All Files, Proj is held for her when the run begins; she shares it with alice, whose walk
        writes it, so it is found after the walk and the filter applies. The note says so, not that it removes nothing."""
        connector = await eve_picked(box_api, db, checkpoints, browsed=True, shared_with=ALICE)

        assert checkpoints.kv[FOLDERS_MARK] == {"applied": '{"exclude": false, "folders": ["400"]}'}
        assert folder_notices(connector) == [] and SCOPE_HELD_ITEM not in item_codes(connector)
        [note] = pending_notices(connector)
        assert "eve@acme.test" in note["message"] and "No action is needed" in note["message"]
        assert "removes nothing" not in note["message"]

    async def test_picked_from_the_browser_it_is_read_as_its_owner_alone(self, box_api, db, checkpoints) -> None:
        """The folder browser offered Proj from eve's All Files and kept her as its owner: the full sync reads Proj as
        her, never as each Box user no walk reads."""
        others = [str(n) for n in range(30, 38)]
        connector = await eve_picked(box_api, db, checkpoints, browsed=True, others=others)

        assert set(proj_reads(box_api)) == {EVE}
        assert len(pending_notices(connector)) == 1 and db.deleted_records == []

    async def test_the_note_is_told_once(self, box_api, db, checkpoints) -> None:
        connector = await eve_picked(box_api, db, checkpoints)
        connector.notify = AsyncMock()

        await connector.run_sync()
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert pending_notices(connector) == [] and folder_notices(connector) == []

    @pytest.mark.parametrize("browsed", [False, True], ids=["no_owner_kept", "picked_from_the_browser"])
    async def test_it_syncs_once_the_owner_signs_in_to_pipeshub(self, box_api, db, checkpoints, browsed) -> None:
        connector = await eve_picked(box_api, db, checkpoints, browsed=browsed)

        db.active_emails.add("eve@acme.test")  # eve signs in to PipesHub
        again_as_a_full_sync(checkpoints)
        connector.notify = AsyncMock()
        await connector.run_sync()

        # Found, so the filter applies: what is outside Proj goes in the same run.
        assert set(db.records) == {PROJ, README}
        assert checkpoints.kv[FOLDERS_MARK] == {"applied": '{"exclude": false, "folders": ["400"]}'}
        assert pending_notices(connector) == [] and folder_notices(connector) == []
        assert SCOPE_HELD_ITEM not in item_codes(connector)
        assert checkpoints.kv[FOLDERS_TOLD]["pending"] == []

    async def test_a_folder_really_not_found_still_warns_while_another_waits(self, box_api, db, checkpoints) -> None:
        """In [Proj (owner not signed in), 999 (no such folder)]: 999 keeps the "not found" warning and holds the filter;
        Proj is only a soft note."""
        connector = await eve_picked(box_api, db, checkpoints, "999")

        [notice] = folder_notices(connector)
        assert "entry 2 of the folder filter were not found" in notice and "eve@acme.test" not in notice
        assert SCOPE_HELD_ITEM in item_codes(connector)
        [note] = pending_notices(connector)
        assert "entry 1 of the folder filter" in note["message"]
        assert set(db.records) == EVERYTHING and db.deleted_records == []
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": ["999"], "left_out": [], "pending": [PROJ]}

    async def test_a_trashed_folder_of_an_owner_not_signed_in_is_still_not_found(
        self, box_api, db, checkpoints,
    ) -> None:
        company(box_api, db)
        box_api.add_user(EVE, "eve@acme.test", "Eve")
        box_api.add_folder(PROJ, "Proj", EVE)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        box_api.trash(PROJ)
        set_filters(connector, folder_ids=listed("in", PROJ))
        again_as_a_full_sync(checkpoints)
        connector.notify = AsyncMock()

        await connector.run_sync()

        [notice] = folder_notices(connector)
        assert "entry 1 of the folder filter were not found" in notice
        assert SCOPE_HELD_ITEM in item_codes(connector) and pending_notices(connector) == []
        assert set(db.records) == EVERYTHING and db.deleted_records == []
        # A trashed folder may be restored: Box's "trashed" answer is not kept as one no user finds.
        assert UNFOUND not in checkpoints.kv

    async def test_what_was_told_stands_while_the_pipeshub_users_cannot_be_read(self, box_api, db, checkpoints) -> None:
        """An incremental run that cannot read the active PipesHub users neither clears the note nor tells it again."""
        connector = await eve_picked(box_api, db, checkpoints)
        connector.notify = AsyncMock()

        db.fail_active_users = True
        await connector.run_sync()
        assert checkpoints.kv[FOLDERS_TOLD]["pending"] == [PROJ]
        db.fail_active_users = False
        await connector.run_sync()

        assert pending_notices(connector) == [] and folder_notices(connector) == []
        assert checkpoints.kv[FOLDERS_TOLD]["pending"] == [PROJ]

    async def test_an_owner_the_owner_filter_leaves_out_adds_nothing_and_is_not_pending(
        self, box_api, db, checkpoints,
    ) -> None:
        """In [Proj] by folder and In [alice] by owner: Proj is found, its owner is left out, so it adds nothing."""
        company(box_api, db)
        box_api.add_user(EVE, "eve@acme.test", "Eve")
        box_api.add_folder(PROJ, "Proj", EVE)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", PROJ), owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)
        connector.notify = AsyncMock()

        await connector.run_sync()

        [notice] = folder_notices(connector)
        assert "add nothing" in connector.notify.await_args_list[-1].kwargs["title"] and "were not found" not in notice
        assert pending_notices(connector) == [] and SCOPE_HELD_ITEM not in item_codes(connector)

    async def test_with_an_owner_hint_an_owner_the_owner_filter_leaves_out_is_found_never_held(
        self, box_api, db, checkpoints,
    ) -> None:
        """As above, with an owner hint naming eve: Proj is found when the run begins, its owner left out, and it never
        waits for her. The owner filter's own owners are found by that run's walk, so the next run tells it adds
        nothing."""
        company(box_api, db)
        box_api.add_user(EVE, "eve@acme.test", "Eve")
        box_api.add_folder(PROJ, "Proj", EVE)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", PROJ), owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)
        await connector.remember_picked_owner(PROJ, EVE)
        connector.notify = AsyncMock()

        await connector.run_sync()

        assert not connector._scope.folders.missing and connector._chosen_pending_owners == {}
        assert checkpoints.kv[FOLDERS_MARK] == {"applied": '{"exclude": false, "folders": ["400"]}'}
        assert pending_notices(connector) == [] and SCOPE_HELD_ITEM not in item_codes(connector)

        await connector.run_sync()

        [notice] = folder_notices(connector)
        assert "add nothing" in connector.notify.await_args_list[-1].kwargs["title"] and "were not found" not in notice
        assert pending_notices(connector) == []

    async def test_users_no_walk_reads_are_read_a_few_at_once(self, box_api, db, checkpoints) -> None:
        """In [Proj, 999 (no such folder)] with nine Box users not signed in to PipesHub: 999 is read as them a few at a
        time, as the folder picker reads Box, not one after another."""
        others = [str(n) for n in range(30, 38)]
        lock, state, two_at_once = threading.Lock(), {"in": 0, "first": True}, threading.Event()

        def read() -> None:
            with lock:
                state["in"] += 1
                first, state["first"] = state["first"], False
                if state["in"] >= 2:
                    two_at_once.set()
            if first:
                # Bounded: read one at a time, no second read reaches Box while the first waits.
                two_at_once.wait(timeout=5)
            with lock:
                state["in"] -= 1

        for user_id in others:
            box_api.add_user(user_id, f"u{user_id}@acme.test", f"U{user_id}")
        for user_id in [EVE, *others]:
            box_api.flip("/2.0/folders/999", user_id, read)

        await eve_picked(box_api, db, checkpoints, "999")

        assert {r.as_user for r in box_api.calls("GET", "/2.0/folders/999")} >= {EVE, *others}
        assert two_at_once.is_set()

    async def test_a_folder_none_of_them_finds_is_not_looked_for_again_under_the_same_filter(
        self, box_api, db, checkpoints,
    ) -> None:
        """In [Proj, 999 (no such folder)]: every user no walk reads answers 404 for 999. The next full sync under the
        same filter reads it as none of them, and 999 is still told as not found."""
        connector = await eve_picked(box_api, db, checkpoints, "999")
        before = len(box_api.calls("GET", "/2.0/folders/999"))

        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert before > 0 and len(box_api.calls("GET", "/2.0/folders/999")) == before
        assert SCOPE_HELD_ITEM in item_codes(connector)
        kept = checkpoints.kv[UNFOUND]
        assert (json.loads(kept["filter"])["folders"], kept["ids"]) == ({"exclude": False, "folders": ["400", "999"]}, ["999"])

    async def test_a_folder_given_later_to_a_user_asked_before_is_found_a_day_on(self, box_api, db, checkpoints) -> None:
        """999 did not exist when every user no walk reads answered 404. Made later in eve's Box, it stays not found
        while that answer is less than a day old, and the first full sync after that finds it: the filter applies."""
        connector = await eve_picked(box_api, db, checkpoints, "999")
        box_api.add_folder("999", "Later", EVE)

        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert SCOPE_HELD_ITEM in item_codes(connector)

        kept = checkpoints.kv[UNFOUND]
        checkpoints.kv[UNFOUND] = {**kept, "at": kept["at"] - UNFOUND_RECHECK_MS - 1}
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert SCOPE_HELD_ITEM not in item_codes(connector)

    async def test_a_user_added_since_is_asked(self, box_api, db, checkpoints) -> None:
        """A Box user who joins after 999 was found as no one, and whom no walk reads either, is asked about it at the
        next full sync: they may see it."""
        connector = await eve_picked(box_api, db, checkpoints, "999")
        before = len(box_api.calls("GET", "/2.0/folders/999"))

        box_api.add_user("7001", "zoe@acme.test", "Zoe")
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert "7001" in {r.as_user for r in box_api.calls("GET", "/2.0/folders/999")[before:]}

    async def test_a_filter_changed_and_changed_back_looks_again(self, box_api, db, checkpoints) -> None:
        """In [Proj, 999], then In [Proj] (found, so nothing is missing), then In [Proj, 999] again: 999 is looked for
        again, not taken from the answer kept under the first filter."""
        connector = await eve_picked(box_api, db, checkpoints, "999")

        set_filters(connector, folder_ids=listed("in", PROJ))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", PROJ, "999"))
        again_as_a_full_sync(checkpoints)
        before = len(box_api.calls("GET", "/2.0/folders/999"))
        await connector.run_sync()

        assert EVE in {r.as_user for r in box_api.calls("GET", "/2.0/folders/999")[before:]}

    async def test_a_changed_filter_looks_again(self, box_api, db, checkpoints) -> None:
        connector = await eve_picked(box_api, db, checkpoints, "999")
        before = len(box_api.calls("GET", "/2.0/folders/999"))

        set_filters(connector, folder_ids=listed("in", PROJ, "999", DOCS))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert EVE in {r.as_user for r in box_api.calls("GET", "/2.0/folders/999")[before:]}
        assert json.loads(checkpoints.kv[UNFOUND]["filter"])["folders"] == {"exclude": False, "folders": ["101", "400", "999"]}

    async def test_a_changed_owner_filter_looks_again(self, box_api, db, checkpoints) -> None:
        """The owner filter decides whom a look reads a folder as: a change to it looks for 999 again."""
        connector = await eve_picked(box_api, db, checkpoints, "999")
        before = len(box_api.calls("GET", "/2.0/folders/999"))

        set_filters(connector, folder_ids=listed("in", PROJ, "999"), owner_ids=listed("not_in", ALICE))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert EVE in {r.as_user for r in box_api.calls("GET", "/2.0/folders/999")[before:]}

    async def test_a_look_with_a_server_error_is_not_kept(self, box_api, db, checkpoints, caplog) -> None:
        """A 503 that outlasts the retries leaves the look unfinished: it is logged, nothing is kept, and the next full
        sync looks again."""
        box_api.fail("GET", "/2.0/folders/999", 503, times=50, as_user=EVE)
        connector = await eve_picked(box_api, db, checkpoints, "999")

        assert UNFOUND not in checkpoints.kv
        [unread] = [r for r in caplog.records if r.getMessage() == "box.scope.owner_probe_unread"]
        assert (unread.item_id, unread.status, unread.operation) == ("999", 503, "folders_get_folder_by_id")
        box_api.faults.clear()
        before = len(box_api.calls("GET", "/2.0/folders/999"))

        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert EVE in {r.as_user for r in box_api.calls("GET", "/2.0/folders/999")[before:]}
        assert checkpoints.kv[UNFOUND]["ids"] == ["999"]

    async def test_pipeshub_users_read_as_none_find_nothing_by_users_no_walk_reads(
        self, box_api, db, checkpoints,
    ) -> None:
        """A read of the active PipesHub users that answers none is taken as one that failed: as no user, every Box user
        would be one no walk reads. Proj is not read as them, so it stays not found, the filter holds and nothing is
        removed."""
        company(box_api, db)
        box_api.add_user(EVE, "eve@acme.test", "Eve")
        box_api.add_folder(PROJ, "Proj", EVE)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", PROJ))
        again_as_a_full_sync(checkpoints)
        connector.notify = AsyncMock()
        db.active_emails.clear()

        await connector.run_sync()

        [notice] = folder_notices(connector)
        assert "entry 1 of the folder filter were not found" in notice
        assert SCOPE_HELD_ITEM in item_codes(connector) and pending_notices(connector) == []
        assert db.deleted_records == []


class TestIncludeByFolderWithOwners:
    async def test_folder_in_and_owner_in_narrow_by_both(self, box_api, db, checkpoints) -> None:
        """In [Docs, Public] by folder and In [alice] by owner: dan's Public is left out by its owner."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", DOCS, PUB), owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == UNDER_DOCS

    async def test_folder_in_and_owner_not_in(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", DOCS, PUB), owner_ids=listed("not_in", ALICE))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == {PUB, FLYER}


class TestIncludeByFolderReindex:
    async def test_the_reindex_puts_what_include_leaves_out_outside_once_applied(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        upload(box_api, "120", "draft.txt", ALICE, DOCS)
        # Stored by a sync before the filter, then left out: placed outside by the reindex check.
        records = [await db.get_record_by_external_id(CONNECTOR_ID, k) for k in (DOCS, SUB, SPEC)]
        saved = FilterCollection.from_dict({"folder_ids": listed("in", SUB)})

        check = await connector.records_outside_sync_filters(records, saved)

        assert check.outside == frozenset()
        assert {r.external_record_id for r in records if r.id in check.unsure} == {DOCS}
        assert await reindex_batch(db, checkpoints, connector, [SUB, SPEC]) == {SUB, SPEC}

    async def test_the_reindex_sends_nothing_out_of_scope(self, box_api, db, checkpoints) -> None:
        """A record the filter leaves out, stored by a run that held it, is not reindexed once the filter applied."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        records = {k: await db.get_record_by_external_id(CONNECTOR_ID, k) for k in EVERYTHING}
        set_filters(connector, folder_ids=listed("in", SUB))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        for k, r in records.items():
            db.records.setdefault(k, r)

        kept = await reindex_batch(db, checkpoints, connector, sorted(EVERYTHING))

        assert kept <= {DOCS, SUB, SPEC} and {SUB, SPEC} <= kept


class TestRemoval:
    async def test_a_new_exclusion_removes_what_was_stored_under_it_contents_first(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        ids = record_ids(db)
        set_filters(connector, folder_ids=listed("not_in", DOCS))
        again_as_a_full_sync(checkpoints)
        start = len(box_api.requests)

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - UNDER_DOCS
        gone = deleted(db, ids)
        assert set(gone) == UNDER_DOCS
        assert gone.index(SPEC) < gone.index(SUB) < gone.index(DOCS) and gone.index(PLAN) < gone.index(DOCS)
        assert reads(db, BOB) == {MINE, TODO}
        assert checkpoints.kv[FOLDERS_MARK] == {"applied": '{"exclude": true, "folders": ["101"]}'}
        # Removed from the graph alone: no call read the subtree again before it went.
        assert touched(box_api, UNDER_DOCS, since=start) == []
        connector.notify.assert_awaited_once()
        assert "4 item(s)" in connector.notify.await_args.kwargs["message"]

    async def test_content_back_in_scope_and_excluded_again_is_removed_again(self, box_api, db, checkpoints) -> None:
        """The applied mark says the exclusion was applied, but its content came back while the filter was cleared:
        the walk meets it stored, so the helper removes it again."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        set_filters(connector)
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == EVERYTHING
        set_filters(connector, folder_ids=listed("not_in", DOCS))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - UNDER_DOCS


class TestRemovalAtScale:
    async def test_an_exclusion_of_most_of_the_records_passes_the_loss_guard_and_is_counted(self, box_api, db, checkpoints) -> None:
        people(box_api, db, ALICE, BOB)
        box_api.add_folder("700", "Big", ALICE)
        for n in range(40):
            box_api.add_file(str(701 + n), f"f{n}.txt", ALICE, parent="700")
        box_api.add_file("799", "kept.txt", ALICE)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        assert len(db.records) == 42
        set_filters(connector, folder_ids=listed("not_in", "700"))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == {"799"}
        messages = [c.kwargs["message"] for c in connector.notify.await_args_list]
        assert any("41 item(s)" in m for m in messages), messages

    async def test_a_mistyped_owner_of_most_of_the_records_removes_nothing(self, box_api, db, checkpoints) -> None:
        people(box_api, db, ALICE, BOB)
        box_api.add_folder("700", "Big", ALICE)
        for n in range(40):
            box_api.add_file(str(701 + n), f"f{n}.txt", ALICE, parent="700")
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, owner_ids=listed("in", "alise@acme.test"))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert len(db.records) == 41 and db.deleted_records == []
        assert [c.kwargs["title"] for c in connector.notify.await_args_list] == [
            "Box: owners in the owner filter were not found",
        ]

    async def test_the_count_is_told_once_and_not_again(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("not_in", DOCS))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert connector.notify.await_count == 1
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert connector.notify.await_count == 1, "a second run with nothing to remove told the admin again"

    async def test_a_failed_removal_is_owed_a_read_and_done_on_the_next_run(self, box_api, db, checkpoints) -> None:
        """The event path does not hold the stream: a removal that failed is owed a read of the record (a mark kept in KV), and the
        read that finds it out of scope again removes it."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        position = stream_position(checkpoints)
        move(box_api, NOTES, DOCS)
        db.failing.add("on_record_deleted")

        await connector.run_sync()
        assert NOTES in db.records
        assert stream_position(checkpoints) not in (None, position) and pending(checkpoints) == [f"item:{NOTES}"]
        db.failing.discard("on_record_deleted")

        await connector.run_sync()
        assert NOTES not in db.records and pending(checkpoints) == []

    @staticmethod
    def refuse_the_marks_that_owe_a_read(connector: BoxConnector) -> Callable[[], None]:
        """The store stops keeping marks just before what waits for its removal is owed a read."""
        owe, answers_again = connector._owe_scope_reads, []

        async def then_refuse(*args: object) -> None:
            answers_again.append(refuse_the_marks(connector, reads=False))
            await owe(*args)

        connector._owe_scope_reads = then_refuse

        def restore() -> None:
            connector._owe_scope_reads = owe
            assert answers_again, "nothing was owed a read"
            answers_again[0]()

        return restore

    async def test_a_removal_that_cannot_be_owed_a_read_is_told_and_the_next_run_removes(
        self, box_api, db, checkpoints,
    ) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        position = stream_position(checkpoints)
        move(box_api, NOTES, DOCS)
        db.failing.add("on_record_deleted")
        restore = self.refuse_the_marks_that_owe_a_read(connector)

        told = await run_incomplete(connector)

        assert "could not read or save its own list of the Box changes" in told
        assert NOTES in db.records and stream_position(checkpoints) == position
        restore()
        db.failing.discard("on_record_deleted")
        await connector.run_sync()
        assert NOTES not in db.records

    async def test_what_the_share_history_met_out_of_scope_and_cannot_owe_a_read_is_told(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """notes.txt is in Docs (excluded) when the share history names it, and a later page of that history fails, so its
        removal waits for a complete run."""
        company(box_api, db)
        box_api.page_cap["/2.0/events"] = 1
        box_api.add_event("COLLABORATION_INVITE", {})
        invite(box_api, NOTES, CAROL, by=ALICE)
        box_api.add_event("COLLABORATION_INVITE", {})
        monkeypatch.setattr(BoxConnector, "SHARE_HISTORY_PAGES", 1)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        monkeypatch.setattr(BoxConnector, "SHARE_HISTORY_PAGES", 5)
        box_api.items[NOTES]["parent"] = DOCS
        box_api.fail("GET", "/2.0/events", 503, times=50, query={"stream_type": "admin_logs", "stream_position": "2"})
        restore = self.refuse_the_marks_that_owe_a_read(connector)

        told = await run_incomplete(connector)

        assert "could not read or save its own list of the Box changes" in told and "run a Full sync" in told
        assert NOTES in db.records
        restore()
        box_api.faults.clear()
        await platform_full_sync(connector, checkpoints, db)
        assert NOTES not in db.records

    async def test_a_move_whose_removal_is_not_complete_is_owed_a_read_and_goes_on_the_next_run(
        self, box_api, db, checkpoints,
    ) -> None:
        """Private (with secret.txt) moved into Docs (excluded): its deletes fail, so the removal is not complete. The
        stream moves on and Private is owed a read; the next run reads it out of scope again and removes both,
        contents first."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        position = stream_position(checkpoints)
        ids = record_ids(db)
        move(box_api, PRIV, DOCS)
        db.failing.add("on_record_deleted")

        await connector.run_sync()
        assert {PRIV, SECRET} <= set(db.records)
        assert stream_position(checkpoints) not in (None, position) and f"item:{PRIV}" in pending(checkpoints)
        db.failing.discard("on_record_deleted")

        await connector.run_sync()
        assert not {PRIV, SECRET} & set(db.records) and deleted(db, ids) == [SECRET, PRIV]
        assert pending(checkpoints) == []

    async def test_a_move_whose_removal_cannot_read_what_is_under_it_keeps_the_cursor(self, box_api, db, checkpoints) -> None:
        """The removal reads what is stored under Private before it deletes anything; that read fails, so nothing goes,
        the stream position stays, and the next run removes Private with secret.txt."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        position = checkpoints.cursor()["cursor"]
        move(box_api, PRIV, DOCS)
        db.failing.add("get_records_by_parent")

        await connector.run_sync()
        assert {PRIV, SECRET} <= set(db.records) and db.deleted_records == []
        assert checkpoints.cursor()["cursor"] == position
        db.failing.discard("get_records_by_parent")

        await connector.run_sync()
        assert not {PRIV, SECRET} & set(db.records)

    async def test_a_move_into_an_excluded_folder_goes_while_an_unrelated_change_is_pending(
        self, box_api, db, checkpoints,
    ) -> None:
        """notes.txt moves into Docs (excluded) on a page where secret.txt's read fails. Nothing pending is stored under
        notes.txt, so removing it can lose nothing in scope: it goes now. secret.txt's change is kept as a mark and
        applied when its read succeeds."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        position = stream_position(checkpoints)
        move(box_api, NOTES, DOCS)
        box_api.items[SECRET]["name"] = "secret-2.txt"
        box_api.add_event("RENAME", {"item_type": "file", "item_id": SECRET, "item_name": "secret-2.txt",
                                          "owned_by": {"type": "user", "id": ALICE}},
                          created_by={"type": "user", "id": ALICE, "login": login(ALICE)})
        box_api.fail("GET", f"/2.0/files/{SECRET}", 500, times=50, as_user=ALICE)

        await connector.run_sync()
        assert NOTES not in db.records and SECRET in db.records
        assert stream_position(checkpoints) not in (None, position) and pending(checkpoints) == [f"item:{SECRET}"]
        box_api.faults.clear()

        await connector.run_sync()
        assert db.records[SECRET].record_name == "secret-2.txt" and pending(checkpoints) == []

    async def test_a_folder_moved_in_waits_while_a_move_out_of_it_is_pending(self, box_api, db, checkpoints) -> None:
        """Private moves into Docs (excluded), and secret.txt moves out of Private to alice's top level, on one page;
        secret.txt's read fails, so it is still stored under Private. Removing Private now would take secret.txt with
        it, though it is in scope in Box: Private waits (owed a read), and goes once secret.txt's move is written."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        move(box_api, PRIV, DOCS)
        move(box_api, SECRET, ROOT)
        box_api.fail("GET", f"/2.0/files/{SECRET}", 500, times=50, as_user=ALICE)

        await connector.run_sync()
        assert {PRIV, SECRET} <= set(db.records) and SECRET in reads(db, ALICE)
        assert {f"item:{PRIV}", f"item:{SECRET}"} <= set(pending(checkpoints))
        box_api.faults.clear()

        await connector.run_sync()
        assert PRIV not in db.records and pending(checkpoints) == []
        assert SECRET in reads(db, ALICE) and db.records[SECRET].parent_external_record_id in (None, "", ROOT)

    async def test_a_failed_removal_in_a_full_sync_leaves_its_unlink_and_is_done_by_the_next_run(
        self, box_api, db, checkpoints,
    ) -> None:
        """zed, outside the enterprise, took back a share with alice with no event: only the platform's unlink after a
        full sync ends it. That full sync applies a new exclusion whose deletes fail: its coverage stays complete, so
        the unlink still runs; the next run, an incremental one, removes what the exclusion leaves out."""
        company(box_api, db)
        box_api.add_file("901", "zed.txt", "99", parent="0")
        collab = box_api.collaborate("901", ALICE)
        connector = await scoped_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert "901" in reads(db, ALICE)
        box_api.collaborations["901"] = [c for c in box_api.collaborations["901"] if c["id"] != collab]
        set_filters(connector, folder_ids=listed("not_in", DOCS))
        db.failing.add("on_record_deleted")

        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert "901" not in reads(db, ALICE)
        assert not UNDER_DOCS & reads(db, BOB)

    async def test_a_removal_a_full_sync_could_not_finish_is_finished_by_the_next_incremental_run(
        self, box_api, db, checkpoints,
    ) -> None:
        """The whole pass of a changed filter runs until one completes: the next run, an incremental one with no event
        on what was left, finishes it."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("not_in", DOCS))
        again_as_a_full_sync(checkpoints)
        db.failing.add("on_record_deleted")
        await connector.run_sync()
        assert UNDER_DOCS <= set(db.records) and FOLDERS_MARK not in checkpoints.kv
        db.failing.discard("on_record_deleted")

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert not UNDER_DOCS & set(db.records)
        assert FOLDERS_MARK in checkpoints.kv


class TestMoves:
    @staticmethod
    def move(api: FakeBoxApi, item_id: str, parent: str) -> None:
        api.items[item_id]["parent"] = parent
        api.add_event(
            "MOVE",
            {"item_type": api.items[item_id]["type"], "item_id": item_id, "item_name": api.items[item_id]["name"],
             "owned_by": {"type": "user", "id": api.items[item_id]["owner"]}},
            created_by={"type": "user", "id": ALICE, "login": login(ALICE)},
        )

    async def synced(self, api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
        company(api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        assert set(db.records) == EVERYTHING - UNDER_DOCS
        return connector

    async def test_a_file_moved_into_an_excluded_folder_is_removed(self, box_api, db, checkpoints) -> None:
        connector = await self.synced(box_api, db, checkpoints)
        ids = record_ids(db)
        self.move(box_api, NOTES, DOCS)

        await connector.run_sync()

        assert NOTES not in db.records and deleted(db, ids) == [NOTES]
        assert NOTES not in reads(db, ALICE)

    async def test_a_file_moved_into_an_excluded_folder_with_no_event_is_removed_by_the_next_walk(
        self, box_api, db, checkpoints,
    ) -> None:
        """The filter was applied before the move, so its whole pass does not run again. The walk does not list Docs;
        the sweep reads notes.txt again as alice, finds it in Docs, and what it met out of scope is removed."""
        connector = await self.synced(box_api, db, checkpoints)
        ids = record_ids(db)
        box_api.items[NOTES]["parent"] = DOCS
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert NOTES not in db.records and deleted(db, ids) == [NOTES]
        assert NOTES not in reads(db, ALICE)

    async def test_a_shared_file_moved_into_an_excluded_folder_with_no_event_is_removed_by_its_owners_path(
        self, box_api, db, checkpoints,
    ) -> None:
        """notes.txt, in Private and shared with carol, moves to Docs with no event. carol's root still shows it; the
        owner's read places it in Docs, and the walk keeps that place for the removal, not the stored one under
        Private: it holds before the sweep runs, which may not read the item again."""
        company(box_api, db)
        box_api.items[NOTES]["parent"] = PRIV
        box_api.collaborate(NOTES, CAROL)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        assert NOTES in reads(db, CAROL)
        ids = record_ids(db)
        box_api.items[NOTES]["parent"] = DOCS
        again_as_a_full_sync(checkpoints)
        sweep = connector._sweep_unreached
        before_sweep: list = []

        async def noted_sweep(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            before_sweep.append(connector._seen.get(NOTES, (None, None))[0])
            return await sweep(*args, **kwargs)

        connector._sweep_unreached = noted_sweep

        await connector.run_sync()

        assert NOTES not in db.records and deleted(db, ids) == [NOTES]
        assert NOTES not in reads(db, CAROL)
        assert before_sweep and before_sweep[0] is not None and DOCS in before_sweep[0].parents

    async def test_a_folder_moved_into_an_excluded_folder_is_removed_with_its_contents(self, box_api, db, checkpoints) -> None:
        connector = await self.synced(box_api, db, checkpoints)
        ids = record_ids(db)
        self.move(box_api, PRIV, DOCS)

        await connector.run_sync()

        assert PRIV not in db.records and SECRET not in db.records
        assert deleted(db, ids) == [SECRET, PRIV]

    async def test_a_file_moved_out_of_an_excluded_folder_is_written(self, box_api, db, checkpoints) -> None:
        connector = await self.synced(box_api, db, checkpoints)
        self.move(box_api, PLAN, "0")

        await connector.run_sync()

        assert db.records[PLAN].parent_external_record_id is None
        assert PLAN in reads(db, ALICE) and PLAN not in reads(db, BOB)

    async def test_a_folder_moved_out_of_an_excluded_folder_is_written_with_its_contents(self, box_api, db, checkpoints) -> None:
        connector = await self.synced(box_api, db, checkpoints)
        self.move(box_api, SUB, "0")

        await connector.run_sync()

        assert db.records[SUB].parent_external_record_id is None
        assert db.records[SPEC].parent_external_record_id == SUB
        assert {SUB, SPEC} <= reads(db, ALICE)


class TestLeakPaths:
    async def test_a_file_two_levels_inside_an_excluded_folder_shared_directly_is_not_stored(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        box_api.add_folder("120", "Deep", ALICE, parent=SUB)
        box_api.add_file("121", "deep.txt", ALICE, parent="120")
        box_api.collaborate("121", CAROL)
        box_api.collaborate("120", DAN)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))

        await connector.run_sync()

        assert not ({"120", "121"} | UNDER_DOCS) & set(db.records)
        assert reads(db, CAROL) == set()
        assert reads(db, DAN) == {PUB, FLYER}

    async def test_a_collaboration_event_on_a_file_in_an_excluded_folder_writes_nothing(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        invite(box_api, SPEC, CAROL, by=ALICE)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert not UNDER_DOCS & set(db.records)
        assert reads(db, CAROL) == set()

    async def test_a_collaborator_invites_someone_to_an_excluded_sub_folder(self, box_api, db, checkpoints) -> None:
        """bob (an editor on Docs) shares Sub with carol: the event's created_by is bob, not the owner."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))
        await connector.run_sync()
        invite(box_api, SUB, CAROL, by=BOB)

        await connector.run_sync()

        assert not {SUB, SPEC} & set(db.records)
        assert reads(db, CAROL) == set()

    async def test_a_collaboration_event_whose_owner_read_fails_writes_nothing_and_is_read_again(
        self, box_api, db, checkpoints,
    ) -> None:
        """The stream moves on and the change is kept as a mark; nothing is written while it cannot be placed, and
        the read that succeeds later places it in Docs, out of scope, and writes nothing either."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        position = stream_position(checkpoints)
        invite(box_api, SPEC, CAROL, by=ALICE)
        box_api.fail("GET", f"/2.0/files/{SPEC}", 500, times=50, as_user=ALICE)

        await connector.run_sync()

        assert not UNDER_DOCS & set(db.records)
        assert reads(db, CAROL) == set()
        assert stream_position(checkpoints) not in (None, position) and pending(checkpoints) == [f"item:{SPEC}"]
        box_api.faults.clear()

        await connector.run_sync()

        assert not UNDER_DOCS & set(db.records) and reads(db, CAROL) == set() and pending(checkpoints) == []

    async def test_a_folder_moved_to_another_owner_is_listed_past_an_excluded_folder_in_it(
        self, box_api, db, checkpoints,
    ) -> None:
        """Docs (holding Sub, excluded, and plan.txt) moves into bob's Mine. The event path lists what is under Docs as its new
        owner before it hands anything over: Sub is passed over, so nothing in it is listed or has its collaborators
        read, and nothing of it is written; plan.txt goes to bob's drive."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))
        await connector.run_sync()
        assert not {SUB, SPEC} & set(db.records)
        for item_id in (DOCS, SUB, SPEC, PLAN):
            box_api.items[item_id]["owner"] = BOB
        move(box_api, DOCS, MINE, by=ALICE)
        start = len(box_api.requests)

        await connector.run_sync()

        assert not {SUB, SPEC} & set(db.records)
        assert {DOCS, PLAN} <= reads(db, BOB) and not {DOCS, PLAN} & reads(db, ALICE)
        assert db.records[PLAN].external_record_group_id == BOB
        assert touched(box_api, {SUB, SPEC}, since=start) == []

    async def test_an_upload_and_a_new_folder_inside_an_excluded_folder_are_not_written(self, box_api, db, checkpoints) -> None:
        """Nothing is read for them: no listing, no collaborator read, and no read of the folders above them."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        start = len(box_api.requests)
        upload(box_api, "130", "new.txt", ALICE, SUB)
        upload(box_api, "131", "NewFolder", ALICE, DOCS, folder=True)

        await connector.run_sync()

        assert not {"130", "131"} & set(db.records)
        assert box_api.calls("GET", "/2.0/folders/131/items") == []
        assert [c for c in touched(box_api, {"130", "131"}, since=start) if "collaborations" in c] == []
        assert touched(box_api, {DOCS, SUB}, since=start) == []

    async def test_a_renamed_excluded_folder_stays_excluded(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        box_api.items[DOCS]["name"] = "Documents"
        box_api.add_event("RENAME", {"item_type": "folder", "item_id": DOCS, "item_name": "Documents",
                                          "owned_by": {"type": "user", "id": ALICE}},
                          created_by={"type": "user", "id": ALICE, "login": login(ALICE)})

        await connector.run_sync()

        assert not UNDER_DOCS & set(db.records)
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert not UNDER_DOCS & set(db.records)

    async def test_an_excluded_folder_moved_elsewhere_stays_excluded(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))
        await connector.run_sync()
        move(box_api, SUB, PRIV)

        await connector.run_sync()
        assert not {SUB, SPEC} & set(db.records)
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert not {SUB, SPEC} & set(db.records)

    async def test_a_move_by_a_collaborator_with_no_owner_in_the_event_into_an_excluded_folder(
        self, box_api, db, checkpoints,
    ) -> None:
        """bob (an editor on Docs) moves Docs/plan.txt into Docs/Sub (excluded). The event names no owner, so the item
        is read as bob, whose path stops at Docs: one read as its owner places it."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))
        await connector.run_sync()
        assert PLAN in db.records
        move(box_api, PLAN, SUB, by=BOB, owned_by=False)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert PLAN not in db.records, "moved into an excluded folder, still stored"
        assert PLAN not in reads(db, BOB)

    async def test_a_new_file_a_collaborator_adds_with_no_owner_in_the_event_is_written(self, box_api, db, checkpoints) -> None:
        """bob (an editor on Docs) adds a file to Docs; the event names no owner, so it is read as bob. One read as alice
        places it in Docs, in scope, and that place is the one it is written under."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))
        await connector.run_sync()
        box_api.add_file("135", "added.txt", ALICE, parent=DOCS)
        box_api.add_event("UPLOAD", {"item_type": "file", "item_id": "135", "item_name": "added.txt"},
                          created_by={"type": "user", "id": BOB, "login": login(BOB)})

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert "135" in db.records and db.records["135"].parent_external_record_id == DOCS
        assert "135" in reads(db, BOB) and "135" in reads(db, ALICE)

    async def test_a_listing_on_the_event_path_reads_no_collaborator_of_an_excluded_folder_in_it(
        self, box_api, db, checkpoints,
    ) -> None:
        """alice moves Docs into Private: the event path lists Docs, where Sub (excluded, shared with carol) is passed
        over before its collaborators are read."""
        company(box_api, db)
        box_api.reports_has_collaborations = True
        box_api.collaborate(SUB, CAROL)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))
        await connector.run_sync()
        start = len(box_api.requests)
        move(box_api, DOCS, PRIV)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert db.records[DOCS].parent_external_record_id == PRIV and PLAN in db.records
        assert touched(box_api, {SUB, SPEC}, since=start) == []
        assert not {SUB, SPEC} & set(db.records)


class TestMovesOfTrees:
    async def test_a_three_level_tree_moved_into_an_excluded_folder_goes_contents_first(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        box_api.add_folder("140", "A", ALICE, parent=PRIV)
        box_api.add_folder("141", "B", ALICE, parent="140")
        box_api.add_file("142", "b.txt", ALICE, parent="141")
        box_api.add_file("143", "a.txt", ALICE, parent="140")
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        ids = record_ids(db)
        move(box_api, PRIV, DOCS)

        await connector.run_sync()

        gone = deleted(db, ids)
        assert set(gone) == {PRIV, SECRET, "140", "141", "142", "143"}
        assert gone.index("142") < gone.index("141") < gone.index("140") < gone.index(PRIV)
        assert gone.index("143") < gone.index("140") and gone.index(SECRET) < gone.index(PRIV)
        messages = [c.kwargs["message"] for c in connector.notify.await_args_list]
        assert any("6 item(s)" in m for m in messages), messages

    async def test_a_two_level_tree_moved_out_of_an_excluded_folder_is_written_whole(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        box_api.add_folder("150", "Deeper", ALICE, parent=SUB)
        box_api.add_file("151", "deeper.txt", ALICE, parent="150")
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        move(box_api, SUB, PRIV)

        await connector.run_sync()

        assert {SUB, SPEC, "150", "151"} <= set(db.records)
        assert {SUB, SPEC, "150", "151"} <= reads(db, ALICE)
        assert not {SUB, SPEC, "150", "151"} & reads(db, BOB)

    async def test_a_move_between_two_excluded_folders_writes_nothing(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS, PRIV))
        await connector.run_sync()
        move(box_api, SPEC, PRIV)

        await connector.run_sync()

        assert not (UNDER_DOCS | {PRIV, SECRET}) & set(db.records)

    async def test_a_folder_moved_out_unseen_whose_write_fails_is_not_removed_by_its_old_place(
        self, box_api, db, checkpoints,
    ) -> None:
        """Sub moved from Docs to Private with no event; then Docs is excluded. The walk finds Sub under Private, but
        Sub's write fails, so its stored parent is still Docs: the removal places it where this run found it."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        box_api.items[SUB]["parent"] = PRIV
        db.fail_write_for.add(SUB)
        set_filters(connector, folder_ids=listed("not_in", DOCS))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert {SUB, SPEC} <= set(db.records), "an in-scope folder was removed by the place it had before"
        # Docs is kept back while Sub is still stored under it; plan.txt goes.
        assert PLAN not in db.records and DOCS in db.records

    async def test_a_folder_moved_out_by_its_event_whose_write_fails_is_not_removed_by_its_old_place(
        self, box_api, db, checkpoints,
    ) -> None:
        """Docs was excluded but its removal failed, so Sub is still stored under it. alice moves Sub to Private (the
        event is read) and Sub's write fails: the removal of what Docs left places Sub where the event's read found it."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("not_in", DOCS))
        again_as_a_full_sync(checkpoints)
        db.failing.add("on_record_deleted")
        await connector.run_sync()
        assert UNDER_DOCS <= set(db.records)
        db.failing.discard("on_record_deleted")
        move(box_api, SUB, PRIV)
        db.fail_write_for.add(SUB)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert {SUB, SPEC} <= set(db.records), "an in-scope folder was removed by the place it had before"
        assert PLAN not in db.records


    async def test_a_folder_the_walk_stops_at_is_placed_where_it_found_it(self, box_api, db, checkpoints) -> None:
        """Sub moved from Docs into a new folder, Holder, with no event; then Docs is excluded. The walk finds Sub in
        Holder and stops there (its budget ends) before writing it: the removal places Sub where the walk found it, not
        under Docs, where it is still stored."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_folder("160", "Holder", ALICE)
        box_api.items[SUB]["parent"] = "160"
        set_filters(connector, folder_ids=listed("not_in", DOCS))
        again_as_a_full_sync(checkpoints)
        connector._walk_budget = lambda: not box_api.calls("GET", "/2.0/folders/160/items")

        await connector.run_sync()

        assert {SUB, SPEC} <= set(db.records), "an in-scope folder was removed by the place it had before"
        assert db.records[SUB].parent_external_record_id == DOCS, "the walk was meant to stop before writing Sub"


class TestFilterChanges:
    async def test_an_exclusion_moved_from_one_folder_to_another(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("not_in", PRIV))

        await platform_full_sync(connector, checkpoints, db)

        assert set(db.records) == EVERYTHING - {PRIV, SECRET}
        assert reads(db, BOB) == {DOCS, SUB, SPEC, PLAN, MINE, TODO}

    async def test_an_exclusion_widened_then_narrowed(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("not_in", SUB, PRIV))
        await platform_full_sync(connector, checkpoints, db)
        assert set(db.records) == EVERYTHING - {SUB, SPEC, PRIV, SECRET}
        set_filters(connector, folder_ids=listed("not_in", PRIV))

        await platform_full_sync(connector, checkpoints, db)

        assert set(db.records) == EVERYTHING - {PRIV, SECRET}

    async def test_an_owner_filter_replaced_by_a_folder_exclusion(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE))
        await connector.run_sync()
        assert set(db.records) == {DOCS, SUB, SPEC, PLAN, PRIV, SECRET, NOTES}
        set_filters(connector, folder_ids=listed("not_in", SUB))

        await platform_full_sync(connector, checkpoints, db)

        assert set(db.records) == EVERYTHING - {SUB, SPEC}

    async def test_the_same_filter_written_another_way_resumes_the_walk(self, box_api, db, checkpoints) -> None:
        """A cut walk under "not in 301" resumes under "not in app.box.com/folder/301": the key is the meaning."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", PUB))
        budget = iter(range(12))
        connector._walk_budget = lambda: next(budget, None) is not None
        await connector.run_sync()
        stopped = checkpoints.kv[WALK_KEY]
        assert stopped["completed_roots"]
        connector._walk_budget = None
        set_filters(connector, folder_ids=listed("not_in", f" https://app.box.com/folder/{PUB}?s=x ", PUB))
        start = len(box_api.requests)

        await connector.run_sync()

        first_root = stopped["completed_roots"][0]
        assert not [c for c in touched(box_api, {first_root}, since=start) if c.endswith("/items")], (
            "an equivalent filter restarted the walk")
        assert set(db.records) == EVERYTHING - {PUB, FLYER}


class TestSeerWalks:
    async def test_a_newly_linked_account_sees_a_share_nested_in_an_excluded_folder(self, box_api, db, checkpoints) -> None:
        """carol joins PipesHub after the walk; her root shows Sub, nested in Docs (excluded). Her seer walk places it by
        its owner's read and stores nothing."""
        company(box_api, db)
        db.active_emails.discard(login(CAROL))
        box_api.collaborate(SUB, CAROL)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        assert not UNDER_DOCS & set(db.records)
        db.active_emails.add(login(CAROL))

        await connector.run_sync()
        assert not UNDER_DOCS & set(db.records)
        assert reads(db, CAROL) == set()
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert not UNDER_DOCS & set(db.records)

    async def test_an_account_linked_anew_sees_a_share_nested_in_an_excluded_folder(self, box_api, db, checkpoints) -> None:
        """carol (Sub shared with her, inside excluded Docs) cannot sign in for a run, then can again: the restore walks
        her root as her (a seer walk), which places Sub by its owner's read and stores nothing."""
        company(box_api, db)
        box_api.collaborate(SUB, CAROL)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        box_api.set_status(CAROL, "inactive")
        await connector.run_sync()
        box_api.set_status(CAROL, "active")

        await connector.run_sync()

        assert not UNDER_DOCS & set(db.records)
        assert reads(db, CAROL) == set()


class TestPlacementGuards:
    async def test_a_share_in_an_excluded_folder_whose_owner_read_fails_is_not_written(self, box_api, db, checkpoints) -> None:
        """carol sees Sub (inside excluded Docs) at her root. alice's read that would place it fails: its place is not
        known, so it is not written, and the run's read is incomplete (no unlink)."""
        company(box_api, db)
        box_api.collaborate(SUB, CAROL)
        box_api.fail("GET", f"/2.0/folders/{SUB}", 500, times=20, as_user=ALICE)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))

        await connector.run_sync()

        assert not UNDER_DOCS & set(db.records)
        assert reads(db, CAROL) == set()
        assert connector.full_sync_coverage().complete is False

    async def test_an_outside_owners_share_outside_any_excluded_folder_is_written(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        box_api.add_folder("960", "ZedShared", "99")
        box_api.add_file("961", "zed-shared.txt", "99", parent="960")
        box_api.collaborate("960", ALICE)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))

        await connector.run_sync()

        assert {"960", "961"} <= set(db.records)
        assert {"960", "961"} <= reads(db, ALICE)

    async def test_an_owners_read_that_names_another_owner_places_nothing(self, box_api, db, checkpoints) -> None:
        """A share read as alice names dan as its owner; read as dan, Box answers with another owner (it changed in
        between): the read places nothing."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        box_api.items[FLYER]["owner"] = ALICE
        connector._start_run()

        place = await connector._owner_view({"id": FLYER, "type": "file", "owned_by": {"type": "user", "id": DAN}})

        assert place is None

    async def test_a_shared_item_read_twice_in_a_batch_is_read_once_as_its_owner(self, box_api, db, checkpoints) -> None:
        """Two collaboration events on spec.md in one batch: the owner's read that places it is made once."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", PRIV))
        await connector.run_sync()
        invite(box_api, SPEC, CAROL, by=ALICE)
        invite(box_api, SPEC, DAN, by=ALICE)
        start = len(box_api.requests)

        await connector.run_sync()

        owner_reads = [r for r in box_api.requests[start:] if r.method == "GET" and r.path == f"/2.0/files/{SPEC}"
                       and r.as_user == ALICE]
        assert len(owner_reads) == 1, owner_reads
        assert SPEC in reads(db, CAROL) and SPEC in reads(db, DAN)


class TestOwnerReadsAcrossARun:
    """A walk early in an incremental run reads a shared item as its owner; Box then changes the item, and the stream
    read later in the same run reports it. The change is applied from a fresh read, in that run."""

    @pytest.mark.parametrize("variant", ["folder-filter", "folder-filter-reads-dropped", "no-filter", "into-excluded"])
    async def test_a_move_reported_later_in_the_run_is_applied(self, box_api, db, checkpoints, variant) -> None:
        """carol, with plan.txt shared with her, cannot sign in for a run, then can again: the walk that restores her, before the stream, reads plan.txt as alice.
        alice then moves plan.txt into Private, shared with nobody, and Box logs the move on the stream. bob, who read
        plan.txt through Docs, loses it. The reads-dropped variant forgets the run's reads before the move; under
        into-excluded, Private is excluded, so plan.txt is removed."""
        company(box_api, db)
        box_api.collaborate(PLAN, CAROL)
        excluded = PRIV if variant == "into-excluded" else SUB
        values = {} if variant == "no-filter" else {"folder_ids": listed("not_in", excluded)}
        connector = await scoped_connector(db, checkpoints, **values)
        await connector.run_sync()
        box_api.set_status(CAROL, "inactive")
        await connector.run_sync()
        box_api.set_status(CAROL, "active")
        assert PLAN in reads(db, BOB) and is_incremental(checkpoints)
        start = len(box_api.requests)
        state: dict[str, Any] = {"owner_read": False, "moved": False}

        def before_the_stream() -> None:
            state["owner_read"] = any(
                r.method == "GET" and r.path == f"/2.0/files/{PLAN}" and r.as_user == ALICE
                for r in box_api.requests[start:]
            )
            if variant == "folder-filter-reads-dropped":
                connector._item_reads.clear()
                connector._owner_reads.clear()
                connector._seen.clear()
            move(box_api, PLAN, PRIV)
            state["moved"] = True

        box_api.flip("/2.0/events", None, before_the_stream)

        await connector.run_sync()
        assert state["moved"], "the move did not land during the run"
        if variant != "no-filter":
            # With no folder filter the restoring walk places nothing by its owner's read: the move is read as usual.
            assert state["owner_read"], "no owner read before the move: the scenario did not happen"
        await connector.run_sync()

        assert PLAN not in reads(db, BOB), f"[{variant}] bob still reads plan.txt after its move into Private"
        if variant == "into-excluded":
            assert not db.live(PLAN), "plan.txt, moved into an excluded folder, is still stored"
        else:
            assert PLAN in reads(db, ALICE) and PLAN in reads(db, CAROL)


class TestUnplaceableOnTheEventPath:
    """alice cannot be acted as (Box refuses As-User for her), so an item event that names no owner, read as its actor,
    cannot be placed by its owner's read."""

    async def test_a_stored_item_that_cannot_be_placed_is_kept_up_to_date(self, box_api, db, checkpoints) -> None:
        """bob renames plan.txt (in Docs, shared with him); the filters cannot place it, and it is stored: it is written
        again from bob's read, so the change is applied."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", SUB))
        await connector.run_sync()
        box_api.refuse_as_user.add(ALICE)
        box_api.items[PLAN]["name"] = "renamed.txt"
        box_api.add_event("RENAME", {"item_type": "file", "item_id": PLAN, "item_name": "renamed.txt"},
                          created_by={"type": "user", "id": BOB, "login": login(BOB)})

        await connector.run_sync()

        assert db.records[PLAN].record_name == "renamed.txt"

    async def test_what_is_in_a_folder_that_cannot_be_placed_is_not_written(self, box_api, db, checkpoints) -> None:
        """Top (excluded) holds Team, shared with bob, which holds Sub, still stored because Top's removal failed. bob
        renames Sub (the event names no owner): Sub cannot be placed, so the file added to it is not written, though
        bob's path, which stops at Team, shows no excluded folder."""
        people(box_api, db, ALICE, BOB)
        box_api.add_folder("170", "Top", ALICE)
        box_api.add_folder("171", "Team", ALICE, parent="170")
        box_api.add_folder("172", "Sub", ALICE, parent="171")
        box_api.add_file("173", "old.txt", ALICE, parent="172")
        box_api.collaborate("171", BOB)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("not_in", "170"))
        again_as_a_full_sync(checkpoints)
        db.failing.add("on_record_deleted")
        await connector.run_sync()
        db.failing.discard("on_record_deleted")
        assert {"171", "172", "173"} <= set(db.records)
        box_api.refuse_as_user.add(ALICE)
        box_api.add_file("174", "new.txt", ALICE, parent="172")
        box_api.add_event("RENAME", {"item_type": "folder", "item_id": "172", "item_name": "Sub"},
                          created_by={"type": "user", "id": BOB, "login": login(BOB)})
        writes = len(db.record_batches)

        await connector.run_sync()

        assert is_incremental(checkpoints)
        assert all(r.external_record_id != "174" for batch in db.record_batches[writes:] for r in batch)
        assert "174" not in db.records and "174" not in reads(db, BOB)

    async def test_a_failed_owner_read_is_not_made_again_for_the_items_next_event(self, box_api, db, checkpoints) -> None:
        """Two collaboration events on spec.md in one batch, and alice's read of it is refused: that read is made once."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", PRIV))
        await connector.run_sync()
        box_api.fail("GET", f"/2.0/files/{SPEC}", 404, times=50, as_user=ALICE)
        invite(box_api, SPEC, CAROL, by=ALICE)
        invite(box_api, SPEC, DAN, by=ALICE)
        start = len(box_api.requests)

        await connector.run_sync()

        owner_reads = [r for r in box_api.requests[start:] if r.method == "GET" and r.path == f"/2.0/files/{SPEC}"
                       and r.as_user == ALICE]
        assert len(owner_reads) == OWNER_READS_FOR_ONE_FAILED_VIEW, owner_reads


class TestScopeKey:
    async def test_a_walk_cut_short_under_one_filter_is_not_resumed_under_another(self, box_api, db, checkpoints) -> None:
        """The filters are part of the walk's generation. A walk resumed after the filter changed would skip
        roots finished under the old one, which the new one may read differently."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", PUB))
        budget = iter(range(12))                                          # discovery, then Docs only
        connector._walk_budget = lambda: next(budget, None) is not None
        await connector.run_sync()
        stopped = checkpoints.kv[WALK_KEY]
        assert stopped["completed_roots"] and stopped["scope_key"]
        connector._walk_budget = None
        set_filters(connector, folder_ids=listed("not_in", MINE))
        start = len(box_api.requests)

        await connector.run_sync()

        first_root = stopped["completed_roots"][0]
        assert touched(box_api, {first_root}, since=start), "the new walk reads the root the old one finished"
        assert WALK_KEY not in checkpoints.kv and checkpoints.cursor()["scope_key"] == connector._scope.key()
        assert set(db.records) == EVERYTHING - {MINE, TODO}

    async def test_a_filter_change_that_keeps_the_stream_position_owes_a_walk(self, box_api, db, checkpoints) -> None:
        """The position says which filters the walk it follows read under: content a widened filter takes in is found
        only by a walk, never by the event stream."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        assert checkpoints.cursor()["scope_key"] == connector._scope.key()
        set_filters(connector)

        await connector.run_sync()

        assert set(db.records) == EVERYTHING
        assert checkpoints.cursor()["scope_key"] == ""


class TestReindex:
    async def test_the_reindex_check_puts_what_an_exclusion_leaves_out_outside(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        records = [await db.get_record_by_external_id(CONNECTOR_ID, k) for k in sorted(EVERYTHING)]
        saved = FilterCollection.from_dict({"folder_ids": listed("not_in", DOCS)})

        check = await connector.records_outside_sync_filters(records, saved)

        assert {r.external_record_id for r in records if r.id in check.outside} == UNDER_DOCS
        assert check.unsure == frozenset()

    async def test_a_record_whose_stored_parent_is_not_stored_is_placed_by_its_owner(self, box_api, db, checkpoints) -> None:
        """zed's Team is shared with alice inside Projects, which no PipesHub user sees, so Projects is not stored. Its
        owner's read places Team (and what is in it) under Projects."""
        people(box_api, db, ALICE)
        box_api.add_user("19", "zed@acme.test", "Zed")
        box_api.add_folder("501", "Projects", "19")
        box_api.add_folder("502", "Team", "19", parent="501")
        box_api.add_file("503", "plan.pdf", "19", parent="502")
        box_api.collaborate("502", ALICE)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        assert set(db.records) == {"502", "503"} and db.records["502"].parent_external_record_id == "501"
        records = [await db.get_record_by_external_id(CONNECTOR_ID, k) for k in ("502", "503")]

        check = await connector.records_outside_sync_filters(records, FilterCollection.from_dict(
            {"folder_ids": listed("not_in", "501")},
        ))

        assert check.outside == {r.id for r in records} and check.unsure == frozenset()

    async def test_under_owner_in_nothing_is_outside_until_a_sync_applied_it(self, box_api, db, checkpoints) -> None:
        """A mistyped owner would put everything outside: until a sync found every owner and applied the filter, what it
        would leave out is unsure, never outside."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        records = [await db.get_record_by_external_id(CONNECTOR_ID, k) for k in sorted(EVERYTHING)]

        check = await connector.records_outside_sync_filters(records, FilterCollection.from_dict(
            {"owner_ids": listed("in", ALICE)},
        ))

        assert check.outside == frozenset()
        assert {r.external_record_id for r in records if r.id in check.unsure} == {MINE, TODO, PUB, FLYER}

    async def test_an_unlinked_record_of_an_owner_kept_by_id_is_not_put_outside(self, box_api, db, checkpoints) -> None:
        """zed, outside the enterprise, is kept (In, by Box ID) and their file is stored with no drive. The share goes
        with no event, so the platform's unlink takes every edge of the file, its stored owner among them, and keeps the
        node. A reindex in a fresh process cannot tell whose it is any more: it is unsure (not queued, not removed),
        never outside, since zed is one the filter keeps (seed 9500787)."""
        company(box_api, db)
        box_api.add_file("901", "zed.txt", "99", parent="0")
        collab = box_api.collaborate("901", ALICE)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, BOB, CAROL, DAN, "99"))
        await connector.run_sync()
        assert "901" in reads(db, ALICE) and db.records["901"].external_record_group_id is None
        box_api.collaborations["901"] = [c for c in box_api.collaborations["901"] if c["id"] != collab]
        await platform_full_sync(connector, checkpoints, db)
        assert "901" in db.unlinked
        record = await db.get_record_by_external_id(CONNECTOR_ID, "901")

        fresh = await ready_connector(db, checkpoints, config_service=connector.config_service)
        check = await fresh.records_outside_sync_filters([record], FilterCollection.from_dict(
            {"owner_ids": listed("in", ALICE, BOB, CAROL, DAN, "99")},
        ))

        assert check.outside == frozenset() and check.unsure == {record.id}
        assert await reindex_batch(db, checkpoints, connector, ["901"]) == set() and "901" in db.records

    async def test_a_record_moved_into_an_excluded_folder_is_kept_by_the_reindex_until_its_event(
        self, box_api, db, checkpoints,
    ) -> None:
        """notes.txt moved into Docs (excluded), its event not read yet. The hook places it by what is stored (the top),
        so it is kept and queued; the move's event then removes it."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        move(box_api, NOTES, DOCS)

        kept = await reindex_batch(db, checkpoints, connector, [NOTES, PRIV])
        assert kept == {NOTES, PRIV} and NOTES in db.records
        await connector.run_sync()

        assert NOTES not in db.records

    async def test_an_owner_read_that_shows_the_top_record_trashed_leaves_it_unsure(self, box_api, db, checkpoints) -> None:
        """zed's Team is shared with alice inside Projects, which is not stored. The owner's read that would place Team
        finds it trashed: Team and what is in it are unsure, not outside."""
        people(box_api, db, ALICE)
        box_api.add_user("19", "zed@acme.test", "Zed")
        box_api.add_folder("501", "Projects", "19")
        box_api.add_folder("502", "Team", "19", parent="501")
        box_api.add_file("503", "plan.pdf", "19", parent="502")
        box_api.collaborate("502", ALICE)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        records = [await db.get_record_by_external_id(CONNECTOR_ID, k) for k in ("502", "503")]
        box_api.trash("502")

        check = await connector.records_outside_sync_filters(records, FilterCollection.from_dict(
            {"folder_ids": listed("not_in", "501")},
        ))

        assert check.outside == frozenset() and check.unsure == {r.id for r in records}

    async def test_an_owner_read_that_names_another_owner_leaves_the_record_unsure(self, box_api, db, checkpoints) -> None:
        """zed's Team, inside Projects (not stored), passed to alice: zed still sees it, but his read names another
        owner, so it places nothing, and Team and what is in it are unsure, not outside."""
        people(box_api, db, ALICE)
        box_api.add_user("19", "zed@acme.test", "Zed")
        box_api.add_folder("501", "Projects", "19")
        box_api.add_folder("502", "Team", "19", parent="501")
        box_api.add_file("503", "plan.pdf", "19", parent="502")
        box_api.collaborate("502", ALICE)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        records = [await db.get_record_by_external_id(CONNECTOR_ID, k) for k in ("502", "503")]
        box_api.items["502"]["owner"] = ALICE
        box_api.items["503"]["owner"] = ALICE

        check = await connector.records_outside_sync_filters(records, FilterCollection.from_dict(
            {"folder_ids": listed("not_in", "501")},
        ))

        assert check.outside == frozenset() and check.unsure == {r.id for r in records}

    async def test_a_reindex_writes_nothing_a_fresh_read_puts_out_of_scope(self, box_api, db, checkpoints) -> None:
        """notes.txt moved into Docs, and the move's event is not read yet. The reindex runs in a process that never
        synced the connector, so its own filters are empty: it reads the saved ones, reads notes.txt afresh, and does
        not write it back."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        await connector.run_sync()
        box_api.items[NOTES]["parent"] = DOCS
        record = await db.get_record_by_external_id(CONNECTOR_ID, NOTES)
        writes = len(db.record_batches)
        api_process = await ready_connector(db, checkpoints, config_service=connector.config_service)

        await api_process.reindex_records([record])

        assert all(r.external_record_id != NOTES for batch in db.record_batches[writes:] for r in batch)
        assert db.reindexed == []


    async def test_a_reindex_under_in_writes_no_file_that_moved_out_of_the_chosen_folder(
        self, box_api, db, checkpoints,
    ) -> None:
        """Folders In [Docs]: plan.txt moved to Private, and the move's event is not read yet. The reindex, which does
        not locate the chosen folders, reads plan.txt as its owner: its path names no chosen folder, so it is not
        written back. spec.md, still under Docs, is."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("in", DOCS))
        await connector.run_sync()
        box_api.items[PLAN]["parent"] = PRIV
        box_api.items[PLAN]["etag"] = box_api.items[SPEC]["etag"] = "1"
        records = [await db.get_record_by_external_id(CONNECTOR_ID, e) for e in (PLAN, SPEC)]
        writes = len(db.record_batches)
        api_process = await ready_connector(db, checkpoints, config_service=connector.config_service)

        await api_process.reindex_records(records)

        written = {r.external_record_id for batch in db.record_batches[writes:] for r in batch}
        published = {r.external_record_id for r in db.reindexed}
        assert PLAN not in written | published
        assert SPEC in written | published


class TestOwnerFilter:
    async def test_an_owner_left_out_is_not_walked_and_none_of_their_content_is_stored(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("not_in", login(DAN)))

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - {PUB, FLYER}
        assert reads(db, ALICE) == {DOCS, SUB, SPEC, PLAN, PRIV, SECRET, NOTES}
        assert touched(box_api, {PUB, FLYER}) == []

    async def test_in_the_company_accounts_syncs_only_their_content(self, box_api, db, checkpoints) -> None:
        """alice given by her Box ID, bob by his login."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, login(BOB).upper()))

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - {PUB, FLYER}
        assert connector.full_sync_coverage().complete is True
        assert touched(box_api, {PUB, FLYER}) == []

    async def test_a_new_owner_filter_removes_what_was_stored(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        ids = record_ids(db)
        set_filters(connector, owner_ids=listed("not_in", DAN))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == EVERYTHING - {PUB, FLYER}
        assert deleted(db, ids) == [FLYER, PUB]
        assert OWNERS_MARK in checkpoints.kv

    async def test_an_owner_left_out_is_removed_where_no_walk_meets_their_content(self, box_api, db, checkpoints) -> None:
        """zed, outside the enterprise, shared a file with alice, then took the share back with no event. No walk meets
        the file any more, and zed is no account the app can act as; the filter's whole pass still removes it."""
        company(box_api, db)
        box_api.add_file("901", "zed.txt", "99", parent="0")
        collab = box_api.collaborate("901", ALICE)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        assert "901" in db.records
        box_api.collaborations["901"] = [c for c in box_api.collaborations["901"] if c["id"] != collab]
        set_filters(connector, owner_ids=listed("not_in", "99@box.test"))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert "901" not in db.records

    async def test_an_owner_found_once_stays_found(self, box_api, db, checkpoints) -> None:
        """zed, outside the enterprise, is kept (In) and found by the walk that meets their file at alice's root. Once
        the share goes with no event, no walk meets zed again; the filter still counts zed as found, so the platform's
        unlink runs and takes the stale share away (seed 81155)."""
        company(box_api, db)
        box_api.add_file("901", "zed.txt", "99", parent="0")
        collab = box_api.collaborate("901", ALICE)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("in", ALICE, "99@box.test"))
        await connector.run_sync()
        assert "901" in reads(db, ALICE) and connector.full_sync_coverage().complete is True
        box_api.collaborations["901"] = [c for c in box_api.collaborations["901"] if c["id"] != collab]

        graph = await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert "901" not in reads(db, ALICE)

    async def test_an_owner_that_is_not_found_removes_nothing(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        set_filters(connector, owner_ids=listed("in", ALICE, "nobody@acme.test"))

        graph = await platform_full_sync(connector, checkpoints, db)

        # Nothing is removed: the walk reads through what the held filter leaves out and writes it again, so the
        # platform's unlink, which runs, finds every record written.
        assert set(db.records) == EVERYTHING and db.deleted_records == [] and not db.unlinked
        graph.unlink_nodes_missed_by_full_sync.assert_awaited_once()
        assert connector.full_sync_coverage().complete is True

    async def test_a_held_owner_filter_does_not_keep_what_box_took_away_with_no_event(self, box_api, db, checkpoints) -> None:
        """Seed 9500712. Owners In names alice and a login that matches nobody (held). bob's todo.txt is trashed and
        dan's Public unshared from alice, both with no event. With no filter the platform full sync's unlink takes both
        away; the held filter must not keep them readable until the typo is fixed. What it leaves out stays stored."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert TODO in reads(db, BOB) and FLYER in reads(db, ALICE)
        set_filters(connector, owner_ids=listed("in", ALICE, "nobody@acme.test"))
        box_api.items.pop(TODO)
        box_api.collaborations[PUB] = []

        await platform_full_sync(connector, checkpoints, db)

        assert TODO not in reads(db, BOB)
        assert not {PUB, FLYER} & reads(db, ALICE)
        assert {MINE, PUB, FLYER} <= set(db.records) and db.deleted_records == []
        assert {MINE} <= reads(db, BOB) and {PUB, FLYER} <= reads(db, DAN)

    async def test_a_changed_item_of_an_owner_left_out_is_not_read(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, owner_ids=listed("not_in", DAN))
        await connector.run_sync()
        box_api.add_file("303", "new.pdf", DAN, parent=PUB)
        box_api.add_event(
            "UPLOAD", {"item_type": "file", "item_id": "303", "item_name": "new.pdf", "owned_by": {"type": "user", "id": DAN}},
            created_by={"type": "user", "id": DAN, "login": login(DAN)},
        )
        start = len(box_api.requests)

        await connector.run_sync()

        assert "303" not in db.records
        assert touched(box_api, {"303"}, since=start) == []


class TestSavedFilters:
    def test_values_that_are_not_ids_or_links_are_refused_when_saved(self) -> None:
        problems = BoxConnector.sync_filter_problems({
            "folder_ids": listed("not_in", "101", "https://app.box.com/folder/102", "Finance", "https://app.box.com/s/abc"),
            "owner_ids": listed("in", "11", "ann@acme.test", "ann"),
        })

        assert problems == [
            "Folders: entry 3 is not a Box folder ID or a folder link (app.box.com/folder/<ID>).",
            "Folders: entry 4 is not a Box folder ID or a folder link (app.box.com/folder/<ID>).",
            "Owners: entry 3 is not a Box user ID or a login email.",
        ]

    async def test_a_saved_value_that_is_not_an_id_stops_the_sync(self, box_api, db, checkpoints) -> None:
        """Saved around the check (an older API client, say): what it meant to exclude cannot be told, so nothing is
        synced rather than everything."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", "Finance"))

        with pytest.raises(FilterSettingsUnavailableError):
            await connector.run_sync()

        assert db.records == {}

    async def test_saved_filters_that_cannot_be_read_stop_the_sync(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", DOCS))
        connector.config_service.config = None

        with pytest.raises(FilterSettingsUnavailableError):
            await connector.run_sync()

        assert db.records == {}


def deleted_external(db, ids: dict[str, str]) -> list[str]:
    return [ids[r] for r in db.deleted_records if r in ids]


class TestIncludeByFolderWithOwnersLeftOut:
    """A chosen folder whose owner the owner filter leaves out is found and adds nothing: it does not hold the folder
    filter, which applies, and the admin is told once that its owner is left out, not that it was not found."""

    async def test_fresh_connector_folder_in_and_owner_in(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(
            db, checkpoints, folder_ids=listed("in", DOCS, PUB), owner_ids=listed("in", ALICE),
        )

        await connector.run_sync()
        # Applied by the first run already: its walk met Public at alice's root, as dan's.
        assert set(db.records) == UNDER_DOCS
        for _ in range(2):
            await connector.run_sync()

        assert set(db.records) == UNDER_DOCS
        # Not held: the folder filter applied.
        assert checkpoints.kv.get(FOLDERS_MARK) == {"applied": '{"exclude": false, "folders": ["101", "301"]}'}
        assert not any("were not found" in n for n in folder_notices(connector)), folder_notices(connector)
        # Told once, by position, why entry 2 adds nothing.
        [told] = folder_notices(connector)
        assert "entry 2 of the folder filter are owned by users the owner filter leaves out" in told
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [], "left_out": [PUB]}
        # Public, met at alice's and dan's roots, is read as dan alone: no other user is tried for it.
        assert {r.as_user for r in box_api.requests if r.path == f"/2.0/folders/{PUB}"} == {DAN}

    async def test_a_folder_left_out_while_another_is_missing_does_not_promise_a_removal(
        self, box_api, db, checkpoints,
    ) -> None:
        """In [Docs, Public, 999] with owner In [alice]: Public adds nothing, and 999 still holds the folder filter, so
        nothing is removed yet; the notice on Public says the removal waits."""
        company(box_api, db)
        connector = await scoped_connector(
            db, checkpoints, folder_ids=listed("in", DOCS, PUB, "999"), owner_ids=listed("in", ALICE),
        )

        await connector.run_sync()

        told = [n for n in folder_notices(connector) if "owned by users the owner filter leaves out" in n]
        assert len(told) == 1 and "entry 2 of the folder filter" in told[0]
        assert "is removed." not in told[0]
        assert "once every folder it names is found" in told[0]
        assert db.deleted_records == []

    async def test_a_nested_folder_of_an_owner_left_out_is_found_by_reading_it_as_that_owner(
        self, box_api, db, checkpoints,
    ) -> None:
        """Dan's Inner sits inside his Public, and the owner filter In [alice] removed both before Inner was chosen: it
        is not stored, no walk meets it at a user's root, and no run learned its owner. After the walk, the run reads it
        as each owner the owner filter leaves out, finds it as dan's, and the folder filter applies in that run."""
        company(box_api, db)
        box_api.add_folder("303", "Inner", DAN, parent=PUB)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert not {PUB, "303"} & set(db.records)
        set_filters(connector, folder_ids=listed("in", DOCS, "303"), owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == UNDER_DOCS
        assert checkpoints.kv.get(FOLDERS_MARK) == {"applied": '{"exclude": false, "folders": ["101", "303"]}'}
        [told] = folder_notices(connector)
        assert "entry 2 of the folder filter are owned by users the owner filter leaves out" in told
        # Read as bob, carol and dan (the owners left out), not as alice, whose content the walk read.
        assert ALICE not in {r.as_user for r in box_api.requests if r.path == "/2.0/folders/303"}

    async def test_a_folder_left_out_is_told_once_and_a_second_one_alone_later(self, box_api, db, checkpoints) -> None:
        """Each chosen folder whose owner is left out is told once: not again when another entry is not found, and a
        second such folder added later is told on its own."""
        company(box_api, db)
        box_api.add_folder("302", "Shelf", DAN)
        connector = await scoped_connector(
            db, checkpoints, folder_ids=listed("in", DOCS, PUB), owner_ids=listed("in", ALICE),
        )
        for _ in range(2):
            await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", DOCS, PUB, "999"), owner_ids=listed("in", ALICE))
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", DOCS, PUB, "302"), owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)
        for _ in range(2):
            await connector.run_sync()

        adds_nothing = [n for n in folder_notices(connector) if "owner filter leaves out" in n]
        assert len(adds_nothing) == 2, folder_notices(connector)
        assert "entry 2 of the folder filter are owned" in adds_nothing[0]
        assert "entry 3 of the folder filter are owned" in adds_nothing[1]
        assert "entry 2" not in adds_nothing[1]
        assert sum("were not found" in n for n in folder_notices(connector)) == 1
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [], "left_out": ["301", "302"]}

    async def test_a_mistyped_folder_with_the_owner_filter_still_holds(self, box_api, db, checkpoints) -> None:
        """A value no owner reads is not found, owner filter or not: nothing is removed and the admin is told."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", DOCS, "999"), owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)

        for _ in range(3):
            await connector.run_sync()

        assert {PRIV, SECRET, NOTES} <= set(db.records)
        assert checkpoints.kv.get(FOLDERS_MARK) in (None, {"applied": None})
        [told] = folder_notices(connector)
        assert "entry 2 of the folder filter were not found" in told

    async def test_public_removed_earlier_then_owner_in(self, box_api, db, checkpoints) -> None:
        """In [Sub] removes Public; then In [Docs, Public] with owner In [alice]: Public is never stored again."""
        connector = await included(box_api, db, checkpoints, SUB)
        assert PUB not in db.records
        set_filters(connector, folder_ids=listed("in", DOCS, PUB), owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)

        for _ in range(3):
            await connector.run_sync()

        assert set(db.records) == UNDER_DOCS
        assert checkpoints.kv.get(FOLDERS_MARK) == {"applied": '{"exclude": false, "folders": ["101", "301"]}'}
        assert not any("were not found" in n for n in folder_notices(connector)), folder_notices(connector)

    async def test_owner_not_in_leaves_the_chosen_folders_owner_out(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(
            db, checkpoints, folder_ids=listed("in", DOCS, PUB), owner_ids=listed("not_in", DAN),
        )

        for _ in range(3):
            await connector.run_sync()

        assert set(db.records) == UNDER_DOCS
        assert checkpoints.kv.get(FOLDERS_MARK) == {"applied": '{"exclude": false, "folders": ["101", "301"]}'}
        assert not any("were not found" in n for n in folder_notices(connector)), folder_notices(connector)

    async def test_owner_filter_first_then_folder_in_never_removes_what_it_leaves_out(
        self, box_api, db, checkpoints,
    ) -> None:
        """Owner In [alice] applied first (dan's Public goes); then folder In [Docs, Public] is added. Public is not
        stored, yet it is found (its owner is learned from the walk), so alice's Private/secret.txt and notes.txt,
        which the filters leave out, are removed."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert PUB not in db.records
        set_filters(connector, folder_ids=listed("in", DOCS, PUB), owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)
        for _ in range(2):
            await connector.run_sync()
        again_as_a_full_sync(checkpoints)
        for _ in range(2):
            await connector.run_sync()

        assert not {PRIV, SECRET, NOTES} & set(db.records), sorted({PRIV, SECRET, NOTES} & set(db.records))
        assert not any("were not found" in n for n in folder_notices(connector)), folder_notices(connector)

    async def test_while_held_by_this_nothing_stored_outside_is_removed(self, box_api, db, checkpoints) -> None:
        """Nothing new outside the chosen folders is written, whatever run finds Public."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        set_filters(connector, folder_ids=listed("in", SUB))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()                      # Public removed
        set_filters(connector, folder_ids=listed("in", DOCS, PUB), owner_ids=listed("in", ALICE))
        again_as_a_full_sync(checkpoints)
        upload(box_api, "130", "later.txt", ALICE, PRIV)
        for _ in range(3):
            await connector.run_sync()
        # Private/secret.txt etc. were removed by In [Sub] earlier; nothing outside Docs is written again.
        assert "130" not in db.records


class TestUnknownBecomesKnown:
    async def test_an_unknown_value_that_becomes_a_folder_applies_and_removes_once(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        ids = record_ids(db)
        set_filters(connector, folder_ids=listed("in", SUB, "999"))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == EVERYTHING and db.deleted_records == []
        assert len(folder_notices(connector)) == 1

        # 999 is created later (a folder of alice's, at her root) with a file.
        upload(box_api, "999", "Later", ALICE, "0", folder=True)
        upload(box_api, "998", "later.txt", ALICE, "999")
        await connector.run_sync()                      # event path writes 999 (chosen) while held
        await connector.run_sync()                      # found: located, whole pass
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        await connector.run_sync()

        assert set(db.records) == {DOCS, SUB, SPEC, "999", "998"}
        gone = deleted_external(db, ids)
        assert sorted(gone) == sorted(set(gone)), f"deleted more than once: {gone}"
        assert set(gone) == EVERYTHING - {DOCS, SUB, SPEC}
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [], "left_out": []}


class TestOperatorAndValueChanges:
    async def test_in_then_not_in_then_in_again(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        assert set(db.records) == {DOCS, SUB, SPEC}

        set_filters(connector, folder_ids=listed("not_in", SUB))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == EVERYTHING - {SUB, SPEC}
        assert reads(db, BOB) == {DOCS, PLAN, MINE, TODO}

        set_filters(connector, folder_ids=listed("in", SUB))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        await connector.run_sync()
        assert set(db.records) == {DOCS, SUB, SPEC}
        assert reads(db, BOB) == {DOCS, SUB, SPEC}

    async def test_in_with_zero_values_is_no_filter(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("in"))
        await connector.run_sync()
        assert set(db.records) == EVERYTHING and db.deleted_records == []
        assert folder_notices(connector) == []

    async def test_in_with_only_blank_values_is_no_filter(self, box_api, db, checkpoints) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("in", "  "))
        await connector.run_sync()
        assert set(db.records) == EVERYTHING and db.deleted_records == []

    async def test_a_value_added_then_removed(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        set_filters(connector, folder_ids=listed("in", SUB, PRIV))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        await connector.run_sync()
        assert set(db.records) == {DOCS, SUB, SPEC, PRIV, SECRET}

        set_filters(connector, folder_ids=listed("in", PRIV))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == {PRIV, SECRET}
        assert reads(db, BOB) == set()


class TestSharedFromOutside:
    async def test_a_collaboration_outside_the_chosen_folder_stays_out(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        invite(box_api, PRIV, CAROL, by=ALICE)
        invite(box_api, SECRET, BOB, by=ALICE)
        invite(box_api, PUB, BOB, by=DAN)
        await connector.run_sync()
        assert set(db.records) == {DOCS, SUB, SPEC}
        assert reads(db, CAROL) == set() and reads(db, BOB) == {DOCS, SUB, SPEC}

        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == {DOCS, SUB, SPEC}
        assert reads(db, CAROL) == set()

    async def test_a_collaboration_on_the_chosen_folder_reaches_it_and_nothing_above(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        invite(box_api, SUB, CAROL, by=ALICE)
        await connector.run_sync()
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert reads(db, CAROL) == {SUB, SPEC}
        assert set(db.records) == {DOCS, SUB, SPEC}


class TestChosenFolderMoves:
    async def test_chosen_folder_moved_under_another_chosen_folder(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB, PRIV)
        assert set(db.records) == {DOCS, SUB, SPEC, PRIV, SECRET}
        move(box_api, SUB, PRIV)
        await connector.run_sync()
        assert {SUB, SPEC, PRIV, SECRET} <= set(db.records)
        assert db.records[SUB].parent_external_record_id == PRIV
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert set(db.records) == {SUB, SPEC, PRIV, SECRET}
        assert reads(db, BOB) == set()

    @pytest.mark.xfail(strict=True, reason="a folder kept only above a chosen folder that moved away stays until a "
                       "full walk: only that folder's record, with its own access; its other content was never stored")
    async def test_the_old_parent_of_a_moved_chosen_folder_goes_without_a_full_walk(self, box_api, db, checkpoints) -> None:
        """Docs was kept only as the folder above Sub. Sub moves to alice's root: Docs is above nothing chosen now.
        Incremental runs only (no full walk): Docs, with bob's access, goes."""
        connector = await included(box_api, db, checkpoints, SUB)
        move(box_api, SUB, "0")
        await connector.run_sync()
        await connector.run_sync()
        assert set(db.records) == {SUB, SPEC}, sorted(db.records)
        assert reads(db, BOB) == set()

    async def test_chosen_folder_trashed_then_restored(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        box_api.trash(SUB)
        for gone in (SUB, SPEC):
            box_api.add_event("DELETE", {"item_type": "folder" if gone == SUB else "file", "item_id": gone,
                                         "item_name": gone, "parent": {"type": "folder", "id": DOCS if gone == SUB else SUB},
                                         "owned_by": {"type": "user", "id": ALICE}},
                              created_by={"type": "user", "id": ALICE, "login": login(ALICE)})
        await connector.run_sync()
        assert not {SUB, SPEC} & set(db.records)

        for back in (SUB, SPEC):
            box_api.items[back] = box_api.trash_bin.pop(back)
        box_api.add_event("UNDELETE", {"item_type": "folder", "item_id": SUB, "item_name": "Sub",
                                       "owned_by": {"type": "user", "id": ALICE}},
                          created_by={"type": "user", "id": ALICE, "login": login(ALICE)})
        await connector.run_sync()
        await connector.run_sync()
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert set(db.records) == {DOCS, SUB, SPEC}
        assert reads(db, BOB) == {DOCS, SUB, SPEC}
        assert checkpoints.kv[FOLDERS_TOLD] == {"told": [], "left_out": []}


class TestFirstSyncNotice:
    async def test_first_sync_under_in_does_not_say_a_real_folder_was_not_found(self, box_api, db, checkpoints) -> None:
        """A new connector set to In on an existing folder: its first walk writes the folder, so the run finds it
        before it tells the admin anything."""
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints, folder_ids=listed("in", SUB))
        await connector.run_sync()
        assert folder_notices(connector) == []
        assert SUB in db.records


class TestReindexUnderIn:
    @pytest.mark.parametrize("held", [False, True])
    async def test_reindex_under_in_keeps_nothing_out_of_scope(self, box_api, db, checkpoints, held: bool) -> None:
        company(box_api, db)
        connector = await scoped_connector(db, checkpoints)
        await connector.run_sync()
        before = {k: await db.get_record_by_external_id(CONNECTOR_ID, k) for k in EVERYTHING}
        set_filters(connector, folder_ids=listed("in", SUB))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        if held:
            set_filters(connector, folder_ids=listed("in", SUB, "999"))
        # Re-store records the filter removed, as a stale copy (a sync from before the filter).
        for k, r in before.items():
            db.records.setdefault(k, r)
        assert PRIV in db.records

        kept = await reindex_batch(db, checkpoints, connector, sorted(EVERYTHING))

        assert {SUB, SPEC} <= kept <= {DOCS, SUB, SPEC}


class TestOwnerChange:
    async def test_a_chosen_folder_given_to_another_owner(self, box_api, db, checkpoints) -> None:
        connector = await included(box_api, db, checkpoints, SUB)
        box_api.items[SUB]["owner"] = BOB
        box_api.items[SPEC]["owner"] = BOB
        box_api.add_event("RENAME", {"item_type": "folder", "item_id": SUB, "item_name": "Sub",
                                     "owned_by": {"type": "user", "id": BOB}},
                          created_by={"type": "user", "id": ALICE, "login": login(ALICE)})
        for _ in range(2):
            await connector.run_sync()
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        await connector.run_sync()
        assert {SUB, SPEC} <= set(db.records)
        assert not {PRIV, SECRET, NOTES, MINE, TODO, PUB, FLYER} & set(db.records)
        # Read as its old owner, Sub names bob as its owner: it is read again as bob, and found.
        assert folder_notices(connector) == []
