"""Box full sync, driven over a fake Box API with the real Box SDK underneath.

The connector, ``BoxDataSource`` and ``box_sdk_gen`` (auth, retries, token
refresh) are real; every HTTP request is answered by an in-memory Box and our
databases are in-memory fakes. SDK retry waits are recorded, not slept.
"""

import logging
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
    run_failed,
    run_incomplete,
    run_may_fail,
    run_refused,
)
from box_walk_worlds import runner_graph, stored_outcome

from app.config.constants.arangodb import AppStatus, MimeTypes
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.box.connector import BoxConnector
from app.connectors.sources.box.governor import SERVER_BACKOFF
from app.models.permission import EntityType, PermissionType

# Tries for a call Box answers with a 5xx: the governor's 1, 4 and 16 s backoffs, then the error.
SERVER_TRIES = len(SERVER_BACKOFF) + 1

ALICE, BOB = "u-alice", "u-bob"
ALICE_EMAIL, BOB_EMAIL = "alice@acme.test", "bob@acme.test"


def enterprise(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    api.add_user(ALICE, ALICE_EMAIL, "Alice")
    api.add_user(BOB, BOB_EMAIL, "Bob")
    db.active_emails.update({ALICE_EMAIL, BOB_EMAIL})


def listings(api: FakeBoxApi, folder_id: str) -> list[Any]:
    return api.calls("GET", f"/2.0/folders/{folder_id}/items")


class TestAuthentication:
    async def test_the_connector_signs_in_with_client_credentials_for_the_enterprise(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert box_api.token_forms[0]["grant_type"] == "client_credentials"
        assert box_api.token_forms[0]["box_subject_type"] == "enterprise"
        assert box_api.token_forms[0]["box_subject_id"] == "ent-1"
        assert {r.token for r in box_api.requests if r.path != "/oauth2/token"} == {"tok-1"}

    async def test_an_expired_token_is_refreshed_and_the_sync_carries_on(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "notes.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        assert (await connector.test_connection_and_access()) is True
        box_api.expire("tok-1")

        await connector.run_sync()

        assert len(box_api.token_forms) == 2
        assert "file-1" in db.records
        assert box_api.requests[-1].token == "tok-2"

    async def test_missing_credentials_fail_init_without_calling_box(self, box_api, db, checkpoints) -> None:
        config = ccg_config()
        del config["auth"]["clientSecret"]
        connector = BoxConnector(
            logging.getLogger("test.box"), db, checkpoints,
            FakeConfigService(CONNECTOR_ID, config), CONNECTOR_ID, "team", "creator-1",
        )

        assert await connector.init() is False
        assert box_api.requests == []
        assert await connector.test_connection_and_access() is False


class TestFullSyncWalk:
    async def test_each_active_user_tree_is_walked_as_that_user(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_user("u-carol", "carol@acme.test")
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.add_file("file-a", "q3.pdf", ALICE, parent="fold-a")
        box_api.add_file("file-b", "bob.docx", BOB)
        box_api.add_file("file-c", "carol.txt", "u-carol")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert set(db.records) == {"fold-a", "file-a", "file-b"}
        assert {r.as_user for r in listings(box_api, ROOT_ID)} == {ALICE, BOB}
        assert {r.as_user for r in listings(box_api, "fold-a")} == {ALICE}
        nested = db.records["file-a"]
        assert nested.parent_external_record_id == "fold-a"
        assert nested.path == "/All Files/Plans/q3.pdf"
        assert nested.external_record_group_id == ALICE
        assert db.records["fold-a"].mime_type == MimeTypes.FOLDER.value
        assert db.records["fold-a"].parent_external_record_id is None
        assert {"u-alice", "0S:alice@acme.test", "u-bob", "0S:bob@acme.test"} <= set(db.record_groups)

    async def test_the_last_page_of_a_folder_ends_the_listing(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.max_page = 2
        for n in range(5):
            box_api.add_file(f"file-{n}", f"doc-{n}.txt", ALICE)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        # Pages by marker: Box refuses an offset past 9,999, and an offset skips items when a folder changes.
        alice_pages = [r.query.get("marker") for r in listings(box_api, ROOT_ID) if r.as_user == ALICE]
        assert alice_pages == [None, "2", "4"]
        assert {r.query.get("usemarker") for r in listings(box_api, ROOT_ID)} == {"True"}
        assert {f"file-{n}" for n in range(5)} <= set(db.records)

    async def test_a_page_after_a_subfolder_is_still_listed_as_the_owner(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.max_page = 2
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.add_file("file-1", "one.txt", ALICE)
        box_api.add_file("file-2", "two.txt", ALICE)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert {r.as_user for r in listings(box_api, ROOT_ID) if r.query.get("marker") == "2"} == {ALICE}
        assert "file-2" in db.records

    async def test_a_second_full_sync_finds_new_files_inside_known_folders(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.add_file("file-1", "one.txt", ALICE, parent="fold-a")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_file("file-2", "two.txt", ALICE, parent="fold-a")
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert "file-2" in db.records

    async def test_an_inactive_user_is_not_walked(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        db.active_emails.discard(BOB_EMAIL)
        box_api.add_file("file-b", "bob.docx", BOB)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "file-b" not in db.records
        assert {r.as_user for r in listings(box_api, ROOT_ID)} == {ALICE}

    async def test_the_extension_filter_skips_files_but_not_folders(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.add_file("file-pdf", "a.pdf", ALICE, parent="fold-a")
        box_api.add_file("file-txt", "b.txt", ALICE, parent="fold-a")
        config = ccg_config(sync={"values": {"file_extensions": {"operator": "in", "type": "list", "value": ["pdf"]}}})
        connector = await ready_connector(db, checkpoints, config)

        await connector.run_sync()

        assert set(db.records) == {"fold-a", "file-pdf"}


class TestSharingAndPermissions:
    async def test_collaborators_become_permissions_and_shared_links_grant_no_one(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_group("g-eng", "Engineering", (BOB,))
        box_api.add_file("file-1", "plan.pdf", ALICE, shared_link_access="company")
        box_api.add_file("file-2", "public.pdf", ALICE, shared_link_access="open")
        box_api.collaborate("file-1", BOB, role="editor")
        box_api.collaborate("file-1", "g-eng", role="viewer", kind="group")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        perms = {p.external_id: p for p in db.permissions["file-1"].values()}
        assert perms[BOB].type == PermissionType.WRITE
        assert perms["g-eng"].entity_type == EntityType.GROUP
        assert "org-1" not in perms                                     # a company link grants no one
        assert db.records["file-1"].is_shared is True
        assert "PUBLIC" not in db.access("file-2")
        assert "g-eng" in db.user_groups

    async def test_a_shared_folder_keeps_its_owner_and_place_in_the_owners_tree(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-p", "Projects", ALICE)
        box_api.add_folder("fold-t", "Team", ALICE, parent="fold-p")
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-t")
        box_api.collaborate("fold-t", BOB)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        # Listed once, by its owner; "Shared with Me" links only where Bob sees it, at his root.
        assert {r.as_user for r in listings(box_api, "fold-t")} == {ALICE}
        for item_id, parent in (("fold-t", "fold-p"), ("file-1", "fold-t")):
            assert db.records[item_id].external_record_group_id == ALICE
            assert db.records[item_id].parent_external_record_id == parent
        assert f"0S:{BOB_EMAIL}" in db.shared_links["fold-t"]
        assert f"0S:{BOB_EMAIL}" not in db.shared_links["file-1"]
        assert db.records["file-1"].path == "/All Files/Projects/Team/plan.pdf"

    async def test_a_second_full_sync_over_stored_shared_files_keeps_their_place_and_saves_the_cursor(
        self, box_api, db, checkpoints
    ) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-p", "Projects", ALICE)
        box_api.add_folder("fold-t", "Team", ALICE, parent="fold-p")
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-t")
        box_api.collaborate("fold-t", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert db.records["file-1"].path == "/All Files/Projects/Team/plan.pdf"
        assert db.records["file-1"].external_record_group_id == ALICE
        assert checkpoints.cursor() is not None

    async def test_a_stored_shared_file_whose_file_record_cannot_be_read_keeps_its_place_and_leaves_no_cursor(
        self, box_api, db, checkpoints
    ) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-t", "Team", ALICE)
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-t")
        box_api.collaborate("fold-t", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        checkpoints.sync_points.clear()
        # Alice out of PipesHub: Bob lists her folder, and a collaborator's listing keeps the stored path.
        db.active_emails.discard(ALICE_EMAIL)
        db.failing.add("get_file_record_by_id")

        await connector.run_sync()

        assert db.records["file-1"].path == "/All Files/Team/plan.pdf"
        assert checkpoints.cursor() is None

    async def test_a_stored_shared_file_with_no_file_node_does_not_hold_back_the_cursor(
        self, box_api, db, checkpoints
    ) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-t", "Team", ALICE)
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-t")
        box_api.collaborate("fold-t", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        checkpoints.sync_points.clear()
        db.missing_file_nodes.add(db.records["file-1"].id)

        await connector.run_sync()

        assert db.records["file-1"].external_record_group_id == ALICE
        assert checkpoints.cursor() is not None

    @pytest.mark.parametrize("fresh_connector", [False, True])
    async def test_a_partial_user_list_does_not_move_a_shared_folder_out_of_its_owners_drive(
        self, box_api, db, checkpoints, fresh_connector
    ) -> None:
        # Box pages users 1000 at a time; Alice lands on the second page.
        box_api.add_user(BOB, BOB_EMAIL, "Bob")
        for n in range(999):
            box_api.add_user(f"u-{n}", f"user{n}@acme.test")
        box_api.add_user(ALICE, ALICE_EMAIL, "Alice")
        db.active_emails.update({ALICE_EMAIL, BOB_EMAIL})
        box_api.add_folder("fold-t", "Team", ALICE)
        box_api.collaborate("fold-t", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.records["fold-t"].external_record_group_id == ALICE
        checkpoints.sync_points.clear()
        box_api.fail("GET", "/2.0/users", 503, times=5, query={"marker": "1000"})
        if fresh_connector:
            connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.records["fold-t"].external_record_group_id == ALICE
        assert checkpoints.cursor() is None

    async def test_a_new_item_shared_during_a_partial_user_list_goes_to_its_known_owners_drive(
        self, box_api, db, checkpoints
    ) -> None:
        box_api.add_user(BOB, BOB_EMAIL, "Bob")
        for n in range(999):
            box_api.add_user(f"u-{n}", f"user{n}@acme.test")
        box_api.add_user(ALICE, ALICE_EMAIL, "Alice")
        db.active_emails.update({ALICE_EMAIL, BOB_EMAIL})
        await (await ready_connector(db, checkpoints)).run_sync()
        box_api.add_file("file-new", "new.pdf", ALICE)
        collab_id = box_api.collaborate("file-new", BOB)
        box_api.add_event(
            "COLLABORATION_INVITE",
            {"type": "collaboration", "id": collab_id, "item": {"type": "file", "id": "file-new"},
             "accessible_by": {"type": "user", "id": BOB, "login": BOB_EMAIL}},
        )
        checkpoints.sync_points.clear()
        box_api.fail("GET", "/2.0/users", 503, times=5, query={"marker": "1000"})
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.records["file-new"].external_record_group_id == ALICE
        assert f"0S:{BOB_EMAIL}" in db.shared_links["file-new"]
        assert checkpoints.cursor() is None

    async def test_a_folder_shared_by_someone_outside_the_org_lives_in_shared_with_me(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-x", "Partner", "ext-1")
        box_api.collaborate("fold-x", BOB)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.records["fold-x"].external_record_group_id is None
        assert f"0S:{BOB_EMAIL}" in db.shared_links["fold-x"]

    async def test_every_page_of_a_file_collaborator_list_is_read(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.default_page = box_api.max_page = 2
        for n in range(3):
            box_api.add_user(f"u-{n}", f"user{n}@acme.test")
        box_api.add_file("file-1", "plan.pdf", ALICE)
        for n in range(3):
            box_api.collaborate("file-1", f"u-{n}")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.access("file-1") == {"user0@acme.test", "user1@acme.test", "user2@acme.test"}

    async def test_a_failed_second_page_of_collaborators_is_read_again_on_the_next_run(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.default_page = box_api.max_page = 2
        for n in range(3):
            box_api.add_user(f"u-{n}", f"user{n}@acme.test")
        box_api.add_file("file-1", "plan.pdf", ALICE)
        for n in range(3):
            box_api.collaborate("file-1", f"u-{n}")
        box_api.fail("GET", "/2.0/files/file-1/collaborations", 503, times=5, query={"marker": "2"})
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "file-1" in db.records
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert db.access("file-1") == {"user0@acme.test", "user1@acme.test", "user2@acme.test"}

    async def test_a_failed_collaborator_read_keeps_the_access_already_stored(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.collaborate("file-1", BOB, role="editor")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.access("file-1") == {BOB_EMAIL}
        box_api.fail("GET", "/2.0/files/file-1/collaborations", 503, times=10)
        checkpoints.sync_points.clear()

        await connector.run_sync()

        # Read by each walk that sees the file (bob's too, at his root): once in the first run, every try in the second.
        alice_reads = [r for r in box_api.calls("GET", "/2.0/files/file-1/collaborations") if r.as_user == ALICE]
        assert len(alice_reads) == 1 + SERVER_TRIES
        assert db.access("file-1") == {BOB_EMAIL}

    async def test_a_forbidden_collaborator_read_is_not_retried(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.fail("GET", "/2.0/files/file-1/collaborations", 403, times=10)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert len(box_api.calls("GET", "/2.0/files/file-1/collaborations")) == 1
        assert sdk_sleeps == []
        assert "file-1" in db.records


class TestInheritedCollaborations:
    async def test_a_folder_s_collaboration_listed_on_its_file_stays_the_folder_s(self, box_api, db, checkpoints) -> None:
        """Box lists a file's own collaboration and the one it inherits from its folder, each naming the item it was
        made on (a FileMini or FolderMini in boxsdk 10): the file keeps only its own."""
        enterprise(box_api, db)
        box_api.add_user("u-carol", "carol@acme.test")
        box_api.add_folder("d1", "Top", ALICE)
        box_api.add_file("f1", "a.txt", ALICE, parent="d1")
        box_api.collaborations["f1"] = [
            {"type": "collaboration", "id": "c-own", "role": "editor", "status": "accepted",
             "item": {"type": "file", "id": "f1", "etag": "0", "sequence_id": "0", "name": "a.txt"},
             "accessible_by": {"type": "user", "id": BOB, "login": BOB_EMAIL, "name": "Bob"}},
            {"type": "collaboration", "id": "c-inherited", "role": "viewer", "status": "accepted",
             "item": {"type": "folder", "id": "d1", "etag": "0", "sequence_id": "0", "name": "Top"},
             "accessible_by": {"type": "user", "id": "u-carol", "login": "carol@acme.test", "name": "Carol"}},
        ]
        connector = await ready_connector(db, checkpoints)

        permissions = await connector._get_permissions("f1", "file", ds=connector.data_source.for_user(ALICE))

        assert [(p.external_id, p.type.name) for p in permissions or []] == [(BOB, "WRITE")]


class TestRateLimitsAndRetries:
    async def test_a_429_waits_for_retry_after_then_succeeds(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.fail("GET", "/2.0/folders/0/items", 429, headers={"Retry-After": "7"}, as_user=ALICE)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert sdk_sleeps == [7.0]
        assert "file-1" in db.records

    async def test_a_brief_server_error_is_retried_with_backoff(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.fail("GET", "/2.0/folders/0/items", 502, times=2, as_user=ALICE)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert len(sdk_sleeps) == 2 and all(s > 0 for s in sdk_sleeps)
        assert "file-1" in db.records

    async def test_retries_stop_after_five_attempts_and_other_users_still_sync(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-a", "a.txt", ALICE)
        box_api.add_file("file-b", "b.txt", BOB)
        box_api.fail("GET", "/2.0/folders/0/items", 429, times=50, as_user=ALICE)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert len([r for r in listings(box_api, ROOT_ID) if r.as_user == ALICE]) == 5
        assert "file-a" not in db.records
        assert "file-b" in db.records

    async def test_a_missing_folder_is_not_retried(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Gone", ALICE)
        box_api.add_file("file-b", "b.txt", BOB)
        box_api.fail("GET", "/2.0/folders/fold-a/items", 404, times=10)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert len(listings(box_api, "fold-a")) == 1
        assert sdk_sleeps == []
        assert "file-b" in db.records


class TestGroups:
    async def test_groups_and_their_members_are_stored(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_group("g-eng", "Engineering", (ALICE, BOB))
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.user_groups["g-eng"].name == "Engineering"
        assert db.group_members["g-eng"] == [ALICE_EMAIL, BOB_EMAIL]

    async def test_every_page_of_groups_is_read(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.default_page = 2
        for n in range(3):
            box_api.add_group(f"g-{n}", f"Group {n}", (ALICE,))
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert {"g-0", "g-1", "g-2"} <= set(db.user_groups)

    async def test_every_page_of_a_group_member_list_is_read(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_user("u-carol", "carol@acme.test")
        box_api.page_cap["/2.0/groups/g-eng/memberships"] = 2
        box_api.add_group("g-eng", "Engineering", (ALICE, BOB, "u-carol"))
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert db.group_members["g-eng"] == [ALICE_EMAIL, BOB_EMAIL, "carol@acme.test"]

    async def test_a_failed_member_read_keeps_the_members_already_stored(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_group("g-eng", "Engineering", (ALICE, BOB))
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/groups/g-eng/memberships", 500, times=10)
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert db.group_members["g-eng"] == [ALICE_EMAIL, BOB_EMAIL]

    async def test_a_failed_group_listing_deletes_no_stored_group(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_group("g-eng", "Engineering", (ALICE,))
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/groups", 503, times=10)
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert db.deleted_groups == []
        assert "g-eng" in db.user_groups

    async def test_a_failed_group_listing_leaves_no_cursor_and_the_next_run_grants_the_group(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_group("g-eng", "Engineering", (BOB,))
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.collaborate("file-1", "g-eng", kind="group")
        box_api.fail("GET", "/2.0/groups", 503, times=5)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "g-eng" not in db.access("file-1")
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert "g-eng" in db.user_groups
        assert "g-eng" in db.access("file-1")

    async def test_a_failed_member_read_of_a_new_group_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_group("g-eng", "Engineering", (BOB,))
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.collaborate("file-1", "g-eng", kind="group")
        box_api.fail("GET", "/2.0/groups/g-eng/memberships", 503, times=5)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "g-eng" not in db.user_groups
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert db.group_members["g-eng"] == [BOB_EMAIL]
        assert "g-eng" in db.access("file-1")

    async def test_a_missing_group_scope_is_explained_and_does_not_force_full_syncs(self, box_api, db, checkpoints, caplog) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.fail("GET", "/2.0/groups", 403, times=10)
        connector = await ready_connector(db, checkpoints)

        with caplog.at_level(logging.ERROR, logger="test.box"):
            await connector.run_sync()

        assert "'Manage groups' scope" in caplog.text and "re-authorize" in caplog.text
        assert checkpoints.cursor() is not None

    async def test_a_group_removed_in_box_is_deleted(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_group("g-eng", "Engineering", (ALICE,))
        box_api.add_group("g-old", "Old", (ALICE,))
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        del box_api.groups["g-old"]
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert db.deleted_groups == ["g-old"]
        assert {"g-eng", "PUBLIC", "ORG_org-1"} <= set(db.user_groups)

    async def test_a_group_deletion_the_database_refuses_is_tried_again_on_the_next_sync(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_group("g-eng", "Engineering", (ALICE,))
        box_api.add_group("g-old", "Old", (ALICE,))
        box_api.add_group("g-older", "Older", (ALICE,))
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        del box_api.groups["g-old"], box_api.groups["g-older"]
        checkpoints.sync_points.clear()
        db.fail_group_delete_for.add("g-old")

        await connector.run_sync()

        assert db.deleted_groups == ["g-older"], "the group after the one that failed is still deleted"
        assert "g-old" in db.user_groups

        db.fail_group_delete_for.clear()
        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.deleted_groups == ["g-older", "g-old"]
        assert {"g-eng", "PUBLIC", "ORG_org-1"} <= set(db.user_groups)


def teams(api: FakeBoxApi, db: FakeBoxRecordsDb, groups: int) -> None:
    """``groups`` Box groups t-0.. with Alice and Bob as members, each the only way Bob reads one of Alice's files."""
    for user_id, login in ((ALICE, ALICE_EMAIL), (BOB, BOB_EMAIL)):
        api.add_user(user_id, login)
        db.active_emails.add(login)
    for g in range(groups):
        api.add_group(f"t-{g}", f"Team {g}", (ALICE, BOB))
        api.add_file(f"plan-{g}", f"plan{g}.pdf", ALICE)
        api.collaborate(f"plan-{g}", f"t-{g}", kind="group")


def team_files(db: FakeBoxRecordsDb, groups: int) -> set[str]:
    return {f"plan-{g}" for g in range(groups)} & db.readable(BOB_EMAIL)


async def platform_full_sync(connector: BoxConnector, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb) -> str:
    """A full sync as the platform runs one (prep deletes the sync points, the runner unlinks what it did not see).
    How the platform stored its end."""
    checkpoints.sync_points.clear()
    graph = runner_graph(db)
    await run_may_fail(run_sync_task(connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"),
                                     start_status=AppStatus.FULL_SYNCING.value))
    return stored_outcome(graph)


GROUPS_GONE = f"/services/connectors/{CONNECTOR_ID}/box_groups_gone"
MARKS = f"/services/connectors/{CONNECTOR_ID}/box/marks"


class TestGroupsKeptOnABadAnswer:
    """A read that cannot map group members keeps the stored ones. When a group list suddenly leaves out many stored
    groups, Box is asked for each: one it still answers for is kept with those members, and one it says is gone (404)
    goes once the next list leaves it out too."""

    @staticmethod
    async def synced_teams(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
                           groups: int) -> BoxConnector:
        teams(box_api, db, groups)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert len(team_files(db, groups)) == groups
        return connector

    @pytest.mark.parametrize("full", [False, True], ids=["incremental", "full"])
    async def test_a_failed_read_of_the_stored_users_keeps_every_groups_members(
        self, box_api, db, checkpoints, full,
    ) -> None:
        teams(box_api, db, groups=3)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert team_files(db, 3) == {"plan-0", "plan-1", "plan-2"}
        db.failing.add("get_all_app_users")                     # a soft read then answers no users, as the stores do

        if full:
            assert await platform_full_sync(connector, checkpoints, db) == "partial"
            told = "\n".join(connector.run_state.problems)
        else:
            told = await run_incomplete(connector)

        assert team_files(db, 3) == {"plan-0", "plan-1", "plan-2"}, "every member mapped to no one"
        assert db.group_members["t-0"] == [ALICE_EMAIL, BOB_EMAIL]
        assert "stored PipesHub users could not be read" in told

        db.failing.discard("get_all_app_users")
        await connector.run_sync()
        assert team_files(db, 3) == {"plan-0", "plan-1", "plan-2"}

    async def test_a_group_event_while_the_stored_users_cannot_be_read_keeps_the_members_and_waits(
        self, box_api, db, checkpoints,
    ) -> None:
        teams(box_api, db, groups=1)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        bob = {"type": "user", "id": BOB, "name": "Bob", "login": BOB_EMAIL}
        box_api.add_event("GROUP_ADD_USER", bob, additional_details={"group_id": "t-0", "group_name": "Team 0"})
        stored_users = db.get_all_app_users
        reads: list[bool] = []

        async def fails_after_the_group_sync(connector_id: str, *, raise_on_error: bool = False) -> list[Any]:
            # The group sync's read answers; the event's, later in the run, fails.
            reads.append(raise_on_error)
            if len(reads) == 1:
                return await stored_users(connector_id, raise_on_error=raise_on_error)
            if raise_on_error:
                raise RuntimeError("database unavailable (get_all_app_users)")
            return []

        db.get_all_app_users = fails_after_the_group_sync

        await run_incomplete(connector)

        assert db.group_members["t-0"] == [ALICE_EMAIL, BOB_EMAIL]
        assert any(m.get("kind") == "group" for m in (checkpoints.kv.get(MARKS) or {}).get("marks") or [])

        assert len(reads) >= 2
        db.get_all_app_users = stored_users
        await connector.run_sync()
        assert not (checkpoints.kv.get(MARKS) or {}).get("marks")

    async def test_a_group_list_that_leaves_out_most_stored_groups_deletes_none_until_the_next_agrees(
        self, box_api, db, checkpoints,
    ) -> None:
        teams(box_api, db, groups=10)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        listed = dict(box_api.groups)
        box_api.groups = {"t-0": listed["t-0"]}

        told = await run_incomplete(connector)

        assert db.deleted_groups == [] and len(team_files(db, 10)) == 10
        assert "no longer shows 9 of the 12 stored groups" in told

        await connector.run_sync()                              # the same answer again: Box means it

        assert sorted(db.deleted_groups) == sorted(f"t-{g}" for g in range(1, 10))
        assert team_files(db, 10) == {"plan-0"}

    async def test_a_group_list_whole_again_keeps_every_group_and_ends_the_hold(self, box_api, db, checkpoints) -> None:
        teams(box_api, db, groups=10)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        listed = dict(box_api.groups)
        box_api.groups = {"t-0": listed["t-0"]}
        await run_incomplete(connector)
        box_api.groups = listed

        await connector.run_sync()

        assert db.deleted_groups == [] and len(team_files(db, 10)) == 10
        assert GROUPS_GONE not in checkpoints.kv

    async def test_each_group_waits_for_its_own_second_list(self, box_api, db, checkpoints) -> None:
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        for g in range(2, 10):
            del box_api.groups[f"t-{g}"]
        await run_incomplete(connector)
        assert db.deleted_groups == []
        del box_api.groups["t-1"]

        told = await run_incomplete(connector)

        assert sorted(db.deleted_groups) == [f"t-{g}" for g in range(2, 10)]
        assert "t-1" in db.user_groups and "no longer shows 1 of the 12 stored groups" in told

    @pytest.mark.parametrize(("groups", "gone"), [(3, 3), (40, 11)], ids=["3-of-5", "11-of-42"])
    async def test_more_groups_gone_than_a_quarter_wait_a_run(self, box_api, db, checkpoints, groups, gone) -> None:
        """The two groups that stand for everyone (public, the whole company) are stored too."""
        connector = await self.synced_teams(box_api, db, checkpoints, groups)
        assert len(db.user_groups) == groups + 2
        missing = sorted(f"t-{g}" for g in range(groups - gone, groups))
        for group_id in missing:
            del box_api.groups[group_id]

        await run_incomplete(connector)
        assert db.deleted_groups == []

        await connector.run_sync()
        assert sorted(db.deleted_groups) == missing

    async def test_a_short_list_box_repeats_deletes_no_group_box_still_answers_for(self, box_api, db, checkpoints) -> None:
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        box_api.unlisted_groups = {f"t-{g}" for g in range(1, 10)}

        told = [await run_incomplete(connector) for _ in range(3)]

        assert db.deleted_groups == [] and len(team_files(db, 10)) == 10
        assert told == [told[0]] * 3 and "no longer shows 9 of the 12 stored groups" in told[0]

        box_api.unlisted_groups = set()
        await connector.run_sync()
        assert GROUPS_GONE not in checkpoints.kv

    async def test_two_short_lists_that_leave_out_as_many_groups_confirm_nothing(self, box_api, db, checkpoints) -> None:
        """Box answers 404 for the members of each group it leaves out, as it may for one the app cannot see."""
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        first, second = {"t-1", "t-2", "t-3", "t-4"}, {"t-5", "t-6", "t-7", "t-8"}

        for hidden in (first, second, first, second):
            box_api.faults.clear()
            box_api.unlisted_groups = hidden
            for group_id in hidden:
                box_api.fail("GET", f"/2.0/groups/{group_id}/memberships", 404, times=9)
            await run_incomplete(connector)

        assert db.deleted_groups == [] and len(team_files(db, 10)) == 10

    @pytest.mark.parametrize("logged", [False, True], ids=["no-event", "deletion-event"])
    async def test_a_group_deleted_in_box_while_the_list_flaps_stops_granting(
        self, box_api, db, checkpoints, logged,
    ) -> None:
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        del box_api.groups["t-9"]
        if logged:
            box_api.add_event("GROUP_DELETION", {"type": "group", "id": "t-9", "name": "Team 9"},
                              additional_details={"group_id": "t-9", "group_name": "Team 9"})
        deleted = []
        for hidden in ({"t-1", "t-2", "t-3"}, {"t-4", "t-5", "t-6"}, {"t-1", "t-2", "t-3"}):
            box_api.unlisted_groups = hidden
            await run_incomplete(connector)
            deleted.append(list(db.deleted_groups))

        assert deleted == ([["t-9"]] * 3 if logged else [[], ["t-9"], ["t-9"]])
        assert team_files(db, 10) == {f"plan-{g}" for g in range(9)}

    async def test_a_member_removed_from_a_held_group_loses_access_in_the_same_run(self, box_api, db, checkpoints) -> None:
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        box_api.unlisted_groups = {f"t-{g}" for g in range(1, 10)}
        box_api.memberships["t-5"].remove(BOB)

        await run_incomplete(connector)

        assert db.group_members["t-5"] == [ALICE_EMAIL]
        assert team_files(db, 10) == {f"plan-{g}" for g in range(10) if g != 5}

    @pytest.mark.parametrize(("status", "times"), [(503, SERVER_TRIES), (403, 1)], ids=["unavailable", "refused"])
    async def test_a_held_group_whose_members_cannot_be_read_keeps_them(
        self, box_api, db, checkpoints, status, times,
    ) -> None:
        """A refusal says the app may not see the group, not that Box no longer has it."""
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        for g in range(1, 10):
            del box_api.groups[f"t-{g}"]
        await run_incomplete(connector)
        box_api.fail("GET", "/2.0/groups/t-5/memberships", status, times=times)

        told = await run_incomplete(connector)

        assert "t-5" not in db.deleted_groups and len(db.deleted_groups) == 8
        assert "plan-5" in team_files(db, 10) and db.group_members["t-5"] == [ALICE_EMAIL, BOB_EMAIL]
        assert "no longer shows 1 of the 12 stored groups" in told

    async def test_groups_kept_unread_leave_the_licences_access_limit_in_place(self, box_api, db, checkpoints) -> None:
        """Most groups are missing from Box's list, and Box shows none of their members: they keep those stored before the
        limit, so the full sync that would lift it leaves it, and nobody comes in by a group that was not read."""
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        db.access_limit = "CREATOR"
        for g in range(1, 10):
            del box_api.groups[f"t-{g}"]
            box_api.fail("GET", f"/2.0/groups/t-{g}/memberships", 403, times=100)

        assert await platform_full_sync(connector, checkpoints, db) == "partial"

        assert db.group_members["t-5"] == [ALICE_EMAIL, BOB_EMAIL] and connector.kept_unread_access is True

    async def test_a_sign_in_refused_while_missing_groups_are_asked_for_ends_the_questions(
        self, box_api, db, checkpoints,
    ) -> None:
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        box_api.unlisted_groups = {f"t-{g}" for g in range(1, 10)}
        box_api.refuse_app_from("GET", "/2.0/groups/t-1/memberships")
        before = len(box_api.requests)

        await run_refused(connector)

        asked = {r.path.split("/")[3] for r in box_api.requests[before:] if r.path.endswith("/memberships")}
        assert asked == {"t-0", "t-1"}
        assert db.deleted_groups == [] and len(team_files(db, 10)) == 10

    async def test_a_group_deleted_and_one_of_the_same_name_settle_by_id(self, box_api, db, checkpoints) -> None:
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        for g in range(1, 5):
            del box_api.groups[f"t-{g}"]
        box_api.add_group("t-1b", "Team 1", (ALICE, BOB))

        await run_incomplete(connector)
        assert db.deleted_groups == []

        await connector.run_sync()
        assert sorted(db.deleted_groups) == ["t-1", "t-2", "t-3", "t-4"]
        assert db.group_members["t-1b"] == [ALICE_EMAIL, BOB_EMAIL]

    @pytest.mark.parametrize("full", [False, True], ids=["incremental", "full"])
    async def test_a_failed_read_of_the_stored_groups_keeps_every_group_and_the_hold(
        self, box_api, db, checkpoints, full,
    ) -> None:
        """The stores answer a failed read with no groups unless asked to raise: none then looks missing."""
        connector = await self.synced_teams(box_api, db, checkpoints, 10)
        box_api.unlisted_groups = {f"t-{g}" for g in range(1, 10)}
        await run_incomplete(connector)
        held = dict(checkpoints.kv[GROUPS_GONE])
        db.failing.add("get_all_user_groups")

        if full:
            assert await platform_full_sync(connector, checkpoints, db) == "partial"
            told = "\n".join(connector.run_state.problems)
        else:
            told = await run_incomplete(connector)

        assert "could not be compared with Box's group list" in told
        assert db.deleted_groups == [] and len(team_files(db, 10)) == 10
        assert db.group_members["t-5"] == [ALICE_EMAIL, BOB_EMAIL]
        assert checkpoints.kv[GROUPS_GONE] == held

    @pytest.mark.parametrize("failure", ["member-list", "stored-users"])
    async def test_a_member_removed_while_a_read_fails_goes_on_the_next_good_run(
        self, box_api, db, checkpoints, failure,
    ) -> None:
        connector = await self.synced_teams(box_api, db, checkpoints, 1)
        box_api.memberships["t-0"].remove(BOB)
        if failure == "member-list":
            box_api.fail("GET", "/2.0/groups/t-0/memberships", 503, times=2 * SERVER_TRIES)
        else:
            db.failing.add("get_all_app_users")

        for _ in range(2):
            await run_incomplete(connector)
        assert team_files(db, 1) == {"plan-0"}
        db.failing.clear()

        await connector.run_sync()
        assert team_files(db, 1) == set()

    async def test_a_deleted_group_whose_stored_copy_cannot_be_looked_up_waits_for_the_next_run(
        self, box_api, db, checkpoints, caplog,
    ) -> None:
        """Box deletes t-0 after this run listed its groups: only the event says so."""
        connector = await self.synced_teams(box_api, db, checkpoints, 1)
        box_api.add_event("GROUP_DELETION", {"type": "group", "id": "t-0", "name": "Team 0"},
                          additional_details={"group_id": "t-0", "group_name": "Team 0"})
        box_api.flip("/2.0/events", None, lambda: box_api.groups.pop("t-0"))
        db.failing.add("get_user_group_by_external_id")

        await connector.run_sync()

        assert db.deleted_groups == [] and team_files(db, 1) == {"plan-0"}
        assert [m["id"] for m in checkpoints.kv[MARKS]["marks"]] == ["t-0"]
        db.failing.clear()
        box_api.add_group("t-0", "Team 0", (ALICE, BOB))
        box_api.flip("/2.0/events", None, lambda: box_api.groups.pop("t-0"))
        await connector.run_sync()
        assert db.deleted_groups == ["t-0"] and team_files(db, 1) == set()

    async def test_a_changed_group_whose_stored_copy_cannot_be_looked_up_waits_for_the_next_run(
        self, box_api, db, checkpoints,
    ) -> None:
        """Bob leaves t-0 after this run read its members: only the event says so. Taken as not stored, the group would be
        written again without its name."""
        connector = await self.synced_teams(box_api, db, checkpoints, 1)
        box_api.add_event("GROUP_REMOVE_USER", {"type": "user", "id": BOB, "login": BOB_EMAIL},
                          additional_details={"group_id": "t-0", "group_name": "Team 0"})
        box_api.flip("/2.0/events", None, lambda: box_api.memberships["t-0"].remove(BOB))
        db.failing.add("get_user_group_by_external_id")

        await connector.run_sync()

        assert team_files(db, 1) == {"plan-0"}
        assert [m["id"] for m in checkpoints.kv[MARKS]["marks"]] == ["t-0"]
        db.failing.clear()
        await connector.run_sync()
        assert team_files(db, 1) == set() and MARKS not in checkpoints.kv
        assert db.user_groups["t-0"].name == "Team 0"

    async def test_a_full_sync_holding_groups_keeps_them_through_its_unlink(self, box_api, db, checkpoints) -> None:
        teams(box_api, db, groups=10)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.groups = {"t-0": box_api.groups["t-0"]}

        assert await platform_full_sync(connector, checkpoints, db) == "partial"

        assert db.deleted_groups == [] and len(team_files(db, 10)) == 10
        assert set(db.user_groups) >= {f"t-{g}" for g in range(10)}

    async def test_a_store_that_cannot_say_what_was_held_deletes_no_group(self, box_api, db, checkpoints) -> None:
        teams(box_api, db, groups=10)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.groups = {"t-0": box_api.groups["t-0"]}
        read = connector.config_service.get_config

        async def get_config(path: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if path.endswith("/box_groups_gone"):
                raise RuntimeError("store unavailable")
            return await read(path, *args, **kwargs)

        connector.config_service.get_config = get_config

        for _ in range(2):
            assert "could not be compared with Box's group list" in await run_incomplete(connector)

        assert db.deleted_groups == [] and len(team_files(db, 10)) == 10

    async def test_a_few_groups_gone_are_deleted_at_once(self, box_api, db, checkpoints) -> None:
        teams(box_api, db, groups=10)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        for g in ("t-8", "t-9", "t-7"):
            del box_api.groups[g]

        await connector.run_sync()

        assert sorted(db.deleted_groups) == ["t-7", "t-8", "t-9"]


class TestEventStreamAnchor:
    async def test_a_full_sync_saves_the_stream_position_it_started_from(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_event("UPLOAD", {"item_type": "file", "item_id": "old", "owned_by": {"id": ALICE}})
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert checkpoints.cursor()["cursor"] == "1"
        assert isinstance(checkpoints.cursor()["cursor_updated_at"], int)

    async def test_a_full_sync_that_fails_leaves_no_cursor_so_the_next_run_is_full_again(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        db.fail_active_users = True
        connector = await ready_connector(db, checkpoints)

        with pytest.raises(RuntimeError):
            await connector.run_sync()

        assert checkpoints.cursor() is None

    async def test_a_full_sync_that_could_not_list_users_saves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.fail("GET", "/2.0/users", 503, times=10)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert checkpoints.cursor() is None

    async def test_a_refused_user_list_is_explained_and_leaves_no_cursor(self, box_api, db, checkpoints, caplog) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-a", "a.txt", ALICE)
        box_api.fail("GET", "/2.0/users", 403, times=1)
        connector = await ready_connector(db, checkpoints)

        with caplog.at_level(logging.ERROR, logger="test.box"):
            told = await run_failed(connector)

        assert "'Manage users' scope" in caplog.text and "'Manage users' scope" in told
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert "file-a" in db.records
        assert checkpoints.cursor() is not None

    async def test_a_user_whose_files_could_not_be_listed_leaves_no_cursor(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-a", "a.txt", ALICE)
        box_api.add_file("file-b", "b.txt", BOB)
        box_api.fail("GET", "/2.0/folders/0/items", 503, times=SERVER_TRIES, as_user=ALICE)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert sdk_sleeps == list(SERVER_BACKOFF)
        assert "file-b" in db.records and "file-a" not in db.records
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert "file-a" in db.records
        assert checkpoints.cursor() is not None

    async def test_a_failed_page_of_share_history_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.fail("GET", "/2.0/events", 503, times=5, query={"stream_type": "admin_logs"})
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert checkpoints.cursor() is None

    async def test_an_unreadable_cursor_fails_the_run_instead_of_starting_over(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        saved = dict(checkpoints.cursor())
        box_api.add_event("COLLABORATION_REMOVE", {"type": "file", "id": "file-1"})
        checkpoints.fail_reads = True

        with pytest.raises(RuntimeError):
            await connector.run_sync()

        assert checkpoints.cursor() == saved



def fail_as_user(connector: BoxConnector, user_id: str, nth: int) -> None:
    """Make the nth view acting as ``user_id`` unusable, as a broken SDK client would be: its every call fails."""
    real = connector.data_source.for_user
    calls = {"n": 0}

    def wrapped(uid: str | None) -> Any:  # noqa: ANN401 - a BoxDataSource view
        view = real(uid)
        if uid == user_id:
            calls["n"] += 1
            if calls["n"] == nth:
                async def unavailable() -> Any:  # noqa: ANN401
                    raise RuntimeError("client unavailable")

                view._get_client = unavailable
        return view

    connector.data_source.for_user = wrapped


def share_history(api: FakeBoxApi, item_id: str, user_id: str) -> None:
    collab_id = api.collaborate(item_id, user_id)
    api.add_event(
        "COLLABORATION_INVITE",
        {"type": "collaboration", "id": collab_id, "item": {"type": api.items[item_id]["type"], "id": item_id},
         "accessible_by": {"type": "user", "id": user_id, "login": api.users[user_id]["login"]}},
        created_by={"type": "user", "id": ALICE, "login": ALICE_EMAIL},
        additional_details={"collab_id": collab_id},
    )


class TestActingAsEachUser:
    async def test_an_unknown_service_account_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-a", "a.txt", ALICE)
        box_api.fail("GET", "/2.0/users/me", 503, times=100)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "file-a" not in db.records
        assert checkpoints.cursor() is None

        box_api.faults.clear()
        await connector.run_sync()

        assert "file-a" in db.records

    async def test_a_walk_that_cannot_act_as_the_user_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-a", "a.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        fail_as_user(connector, ALICE, nth=2)

        await connector.run_sync()

        assert "file-a" not in db.records
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert "file-a" in db.records

    async def test_an_unknown_service_account_gives_no_one_its_files(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("svc-file", "service.txt", SERVICE_ACCOUNT_ID)
        box_api.fail("GET", "/2.0/users/me", 503, times=100)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "svc-file" not in db.records

    async def test_a_walk_that_cannot_act_as_the_user_gives_them_no_other_files(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("svc-file", "service.txt", SERVICE_ACCOUNT_ID)
        connector = await ready_connector(db, checkpoints)
        fail_as_user(connector, ALICE, nth=2)

        await connector.run_sync()

        assert "svc-file" not in db.records

    async def test_an_unread_root_leaves_no_cursor_and_the_next_run_links_shared_files(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        share_history(box_api, "file-1", BOB)
        box_api.fail("GET", "/2.0/folders/0", 503, times=5, as_user=BOB)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert f"0S:{BOB_EMAIL}" not in db.shared_links["file-1"]
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert f"0S:{BOB_EMAIL}" in db.record_groups
        assert f"0S:{BOB_EMAIL}" in db.shared_links["file-1"]

    async def test_a_drive_that_cannot_act_as_the_user_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        share_history(box_api, "file-1", BOB)
        connector = await ready_connector(db, checkpoints)
        fail_as_user(connector, BOB, nth=1)

        await connector.run_sync()

        assert f"0S:{BOB_EMAIL}" not in db.record_groups
        assert checkpoints.cursor() is None

    async def test_a_drive_that_cannot_be_saved_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        db.failing.add("on_new_record_groups")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert checkpoints.cursor() is None

        db.failing.clear()
        await connector.run_sync()

        assert {ALICE, f"0S:{ALICE_EMAIL}"} <= set(db.record_groups)


class TestDatabaseFailuresDuringAFullSync:
    async def test_an_item_that_could_not_be_processed_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-a", "a.txt", ALICE)
        db.fail_lookup_for.add("file-a")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "file-a" not in db.records
        assert checkpoints.cursor() is None

        db.fail_lookup_for.clear()
        await connector.run_sync()

        assert "file-a" in db.records

    async def test_an_update_that_could_not_be_saved_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-a", "a.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        checkpoints.sync_points.clear()
        box_api.items["file-a"]["modified_at"] = "2024-06-01T00:00:00Z"
        db.fail_write_for.add("file-a")

        await connector.run_sync()

        assert checkpoints.cursor() is None

    async def test_virtual_groups_that_could_not_be_saved_leave_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-a", "a.txt", ALICE)
        db.fail_group_write_for.add("PUBLIC")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "ORG_org-1" not in db.user_groups
        assert checkpoints.cursor() is None

        db.fail_group_write_for.clear()
        await connector.run_sync()

        assert {"PUBLIC", "ORG_org-1"} <= set(db.user_groups)
        assert checkpoints.cursor() is not None

    async def test_a_share_whose_collaborator_could_not_be_looked_up_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        # Bob's own walk would list the file at his root; as an account that is not a PipesHub user he is not walked,
        # so only the share history links it.
        db.active_emails.discard(BOB_EMAIL)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        share_history(box_api, "file-1", BOB)
        db.failing.add("get_app_user_by_email")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        # The walk read file-1 in full, so its replayed event is dropped: no lookup is made, nothing can
        # hold the full sync, and Bob, who is not a PipesHub user, is not linked to a "Shared with Me" he cannot open.
        assert f"0S:{BOB_EMAIL}" not in db.shared_links.get("file-1", set())
        assert checkpoints.cursor() is not None
        assert not [r for r in box_api.calls("GET", "/2.0/files/file-1") if r.as_user == BOB]


def revoke_history(api: FakeBoxApi, item_id: str, user_id: str, *, with_login: bool = True, with_item: bool = True) -> str:
    """Remove ``user_id``'s collaboration on ``item_id`` in Box and log the removal event."""
    collab = next(c for c in api.collaborations[item_id] if c["accessible_by"]["id"] == user_id)
    api.collaborations[item_id].remove(collab)
    accessible_by = {"type": "user", "id": user_id}
    if with_login:
        accessible_by["login"] = api.users[user_id]["login"]
    source: dict[str, Any] = {"type": "collaboration", "id": collab["id"], "accessible_by": accessible_by}
    if with_item:
        source["item"] = {"type": api.items[item_id]["type"], "id": item_id}
    api.add_event("COLLABORATION_REMOVE", source, created_by={"type": "user", "id": ALICE, "login": ALICE_EMAIL})
    return collab["id"]


class TestReplayedShareLookups:
    async def test_a_grantee_who_could_not_be_looked_up_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        # Bob's own walk would list the file at his root; as an account that is not a PipesHub user he is not walked,
        # so only the share history links it.
        db.active_emails.discard(BOB_EMAIL)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        collab_id = box_api.collaborate("file-1", BOB)
        box_api.add_event(
            "COLLABORATION_INVITE",
            {"type": "collaboration", "id": collab_id, "item": {"type": "file", "id": "file-1"}, "accessible_by": {"type": "user", "id": BOB}},
            created_by={"type": "user", "id": ALICE, "login": ALICE_EMAIL},
        )
        box_api.fail("GET", f"/2.0/users/{BOB}", 503, times=5)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        # The walk read file-1 in full, so its replayed event is dropped: no lookup is made, nothing can
        # hold the full sync, and Bob, who is not a PipesHub user, is not linked to a "Shared with Me" he cannot open.
        assert f"0S:{BOB_EMAIL}" not in db.shared_links["file-1"]
        assert checkpoints.cursor() is not None and not box_api.calls("GET", f"/2.0/users/{BOB}")

    async def test_an_owner_who_could_not_be_looked_up_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        collab_id = box_api.collaborate("file-1", BOB)
        box_api.add_event(
            "COLLABORATION_INVITE",
            {"type": "collaboration", "id": collab_id, "item": {"type": "file", "id": "file-1"},
             "accessible_by": {"type": "user", "id": BOB, "login": BOB_EMAIL}},
        )
        box_api.fail("GET", "/2.0/files/file-1", 503, times=5)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        # The walk read file-1 in full, so its replayed event is dropped: no lookup is made, nothing can
        # hold the full sync, and Bob, who is not a PipesHub user, is not linked to a "Shared with Me" he cannot open.
        assert checkpoints.cursor() is not None and not box_api.calls("GET", "/2.0/files/file-1")
        assert BOB_EMAIL in db.access("file-1")

    async def test_a_removed_collaborator_who_could_not_be_looked_up_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.collaborate("file-1", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        checkpoints.sync_points.clear()
        revoke_history(box_api, "file-1", BOB, with_login=False)
        box_api.fail("GET", f"/2.0/users/{BOB}", 503, times=5)

        await connector.run_sync()

        # The walk's complete read of file-1 already took the grant Box no longer lists. The replayed
        # removal is dropped, and replayed history never revokes on read, so no lookup is made.
        assert BOB_EMAIL not in db.access("file-1")
        assert checkpoints.cursor() is not None and not box_api.calls("GET", f"/2.0/users/{BOB}")

        await connector.run_sync()

        assert BOB_EMAIL not in db.access("file-1")

    async def test_a_removal_whose_collaboration_could_not_be_looked_up_leaves_no_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.collaborate("file-1", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        checkpoints.sync_points.clear()
        collab_id = revoke_history(box_api, "file-1", BOB, with_item=False)
        box_api.fail("GET", f"/2.0/collaborations/{collab_id}", 503, times=5)

        await connector.run_sync()

        # A removal that names no item is counted and reported, never looked up; the walk read file-1 in full.
        assert BOB_EMAIL not in db.access("file-1")
        assert checkpoints.cursor() is not None and not box_api.calls("GET", f"/2.0/collaborations/{collab_id}")

    @pytest.mark.parametrize("failing", ["remove_user_access_to_record", "get_records_by_parent"])
    async def test_a_folder_removal_that_could_not_be_applied_leaves_no_cursor(self, box_api, db, checkpoints, failing) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Team", ALICE)
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-a")
        box_api.collaborate("fold-a", BOB)
        box_api.collaborate("file-1", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        checkpoints.sync_points.clear()
        revoke_history(box_api, "fold-a", BOB)
        box_api.collaborations["file-1"].clear()
        db.failing.add(failing)

        await connector.run_sync()

        # The walk's complete reads already took the grants Box no longer lists. The replayed removal is
        # dropped, so nothing the processor could fail at is called for it.
        assert BOB_EMAIL not in db.access("file-1") and "fold-a" not in db.readable(BOB_EMAIL)
        assert checkpoints.cursor() is not None

        db.failing.clear()
        await connector.run_sync()

        assert BOB_EMAIL not in db.access("file-1")


def history_calls(api: FakeBoxApi) -> list[str]:
    return [r.query["stream_position"] for r in api.calls("GET", "/2.0/events") if r.query.get("stream_type") == "admin_logs"]


def history_position(checkpoints: FakeCheckpointStore) -> str | None:
    for key, value in checkpoints.sync_points.items():
        if key.endswith("/records/share_history_position"):
            return value.get("position")
    return None


class TestShareHistoryLimit:
    async def test_shares_past_the_history_page_cap_are_applied_on_the_next_run(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        # Bob's own walk would list the file at his root; as an account that is not a PipesHub user he is not walked,
        # so only the share history links it.
        db.active_emails.discard(BOB_EMAIL)
        box_api.page_cap["/2.0/events"] = 1
        for _ in range(200):
            box_api.add_event("COLLABORATION_INVITE", {})
        box_api.add_file("file-1", "plan.pdf", ALICE)
        share_history(box_api, "file-1", BOB)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        # The full sync settles; the history past its page cap is paged on by ordinary runs, as incremental
        # work, with no walk.
        assert f"0S:{BOB_EMAIL}" not in db.shared_links.get("file-1", set())
        assert history_position(checkpoints) == "200"
        assert checkpoints.cursor() is not None
        walks = len(box_api.calls("GET", f"/2.0/folders/{ROOT_ID}/items"))

        await connector.run_sync()

        assert history_calls(box_api)[200] == "200"
        assert f"0S:{BOB_EMAIL}" in db.shared_links["file-1"]
        assert len(box_api.calls("GET", f"/2.0/folders/{ROOT_ID}/items")) == walks

    async def test_a_refused_history_page_stays_pending_for_the_next_run(self, box_api, db, checkpoints) -> None:
        """Box refuses the paged-on history once (403): the position stays pending, and the next run reads it."""
        enterprise(box_api, db)
        db.active_emails.discard(BOB_EMAIL)
        box_api.page_cap["/2.0/events"] = 1
        for _ in range(200):
            box_api.add_event("COLLABORATION_INVITE", {})
        box_api.add_file("file-1", "plan.pdf", ALICE)
        share_history(box_api, "file-1", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert history_position(checkpoints) == "200"
        box_api.fail("GET", "/2.0/events", 403, times=1, query={"stream_type": "admin_logs", "stream_position": "200"})

        await connector.run_sync()
        assert f"0S:{BOB_EMAIL}" not in db.shared_links.get("file-1", set())

        await connector.run_sync()

        assert f"0S:{BOB_EMAIL}" in db.shared_links["file-1"]

    async def test_a_later_full_sync_resumes_the_history_instead_of_starting_over(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        share_history(box_api, "file-1", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        first_run = len(history_calls(box_api))
        box_api.add_file("file-2", "later.pdf", ALICE)
        share_history(box_api, "file-2", BOB)
        checkpoints.cursor()["cursor_updated_at"] = 0

        await connector.run_sync()

        assert history_calls(box_api)[first_run] == "1"
        assert f"0S:{BOB_EMAIL}" in db.shared_links["file-2"]

    async def test_a_failed_history_page_is_read_again_from_where_it_stopped(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.page_cap["/2.0/events"] = 1
        box_api.add_file("file-1", "one.pdf", ALICE)
        box_api.add_file("file-2", "two.pdf", ALICE)
        share_history(box_api, "file-1", BOB)
        share_history(box_api, "file-2", BOB)
        box_api.fail("GET", "/2.0/events", 503, times=5, query={"stream_type": "admin_logs", "stream_position": "1"})
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert history_position(checkpoints) == "1"
        assert checkpoints.cursor() is None

        await connector.run_sync()

        assert history_calls(box_api)[-2:] == ["1", "2"]
        assert f"0S:{BOB_EMAIL}" in db.shared_links["file-2"]
