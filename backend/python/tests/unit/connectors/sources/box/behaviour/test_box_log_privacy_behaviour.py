"""No email address in the Box connector's log lines, over a full sync and an incremental sync, against a fake Box API.

Box accounts sign in with their email address, and the connector knows it for every account and collaborator. Its log
lines name an account by its Box id (``source_user_id``) instead (docs/logging.md, "Personal data").
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from box_behaviour_fakes import SERVICE_ACCOUNT_ID, ready_connector

from tests.support.log_capture import assert_not_logged

if TYPE_CHECKING:
    import pytest
    from box_behaviour_fakes import FakeBoxApi, FakeBoxRecordsDb

ALICE, BOB, CAROL = "u-alice", "u-bob", "u-carol"
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
# What every LogRecord carries; anything else on one came from `extra=`.
STANDARD = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}


def enterprise(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    for user_id, name in ((ALICE, "Alice"), (BOB, "Bob"), (CAROL, "Carol")):
        api.add_user(user_id, f"{name.lower()}@acme.test", name)
        db.active_emails.add(f"{name.lower()}@acme.test")
    api.add_group("g-eng", "Engineering", (BOB,))
    api.add_folder("fold-1", "Docs", ALICE)
    api.add_file("file-1", "plan.txt", ALICE, parent="fold-1")
    api.collaborate("fold-1", BOB)
    api.collaborate("fold-1", "g-eng", kind="group")
    api.add_file("file-2", "notes.txt", ALICE)
    api.collaborate("file-2", CAROL)
    api.add_file("file-b", "todo.txt", BOB)


def mini(api: FakeBoxApi, user_id: str) -> dict[str, Any]:
    return {"type": "user", "id": user_id, "login": api.users[user_id]["login"], "name": api.users[user_id]["name"]}


def collab_source(api: FakeBoxApi, item_id: str, grantee: dict[str, str]) -> dict[str, Any]:
    """A COLLABORATION_* event's flat source, as the enterprise stream sends it."""
    item = api.items[item_id]
    return {f"{item['type']}_id": item_id, f"{item['type']}_name": item["name"], **grantee,
            "parent": {"type": "folder", "id": item["parent"]}, "owned_by": mini(api, item["owner"])}


def item_source(api: FakeBoxApi, item_id: str) -> dict[str, Any]:
    item = api.items[item_id]
    return {"item_type": item["type"], "item_id": item_id, "item_name": item["name"],
            "parent": {"type": "folder", "id": item["parent"]}, "owned_by": mini(api, item["owner"])}


def leaks(records: list[logging.LogRecord]) -> list[str]:
    """Each record's text that holds an email: the message, its arguments, its fields and its stack."""
    found = []
    for record in records:
        texts = [record.getMessage(), record.exc_text or ""]
        texts += [str(value) for key, value in record.__dict__.items() if key not in STANDARD]
        found += [f"{record.name} {record.levelname} {record.getMessage()!r}" for text in texts if EMAIL.search(text)]
    return found


def scanned(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The connector's own lines at every level, and every other line a service would print (INFO and up)."""
    return [r for r in caplog.records
            if r.name == "test.box" or r.name.startswith("app.") or r.levelno >= logging.INFO]


class TestNoEmailInTheLog:
    async def test_a_full_and_an_incremental_sync_log_ids_and_no_email(self, box_api, db, checkpoints, caplog) -> None:
        caplog.set_level(logging.DEBUG)
        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert leaks(scanned(caplog)) == []
        assert [r for r in caplog.records if r.getMessage() == "box.walk.done"], "the full sync's walk did not run"
        assert {"file-1", "file-2", "file-b"} <= set(db.records)
        caplog.clear()

        # A share granted by id only (so its email is looked up), a user's and a group's share removed, an upload,
        # a delete, an account change and a download; Shared with Me cannot be saved, so its failure is logged.
        box_api.add_file("file-3", "spec.md", ALICE)
        collab_id = box_api.collaborate("file-3", CAROL)
        box_api.add_event("COLLABORATION_INVITE", collab_source(box_api, "file-3", {"user_id": CAROL, "user_name": "Carol"}),
                          created_by=mini(box_api, ALICE), additional_details={"collab_id": collab_id, "role": "Viewer"})
        box_api.collaborations["fold-1"] = [c for c in box_api.collaborations["fold-1"] if c["accessible_by"]["id"] != BOB]
        box_api.add_event("COLLABORATION_REMOVE", collab_source(box_api, "fold-1", {"user_id": BOB, "user_name": "Bob"}),
                          created_by=mini(box_api, ALICE))
        box_api.collaborations["fold-1"] = []
        box_api.add_event("COLLABORATION_REMOVE",
                          collab_source(box_api, "fold-1", {"group_id": "g-eng", "group_name": "Engineering"}),
                          created_by=mini(box_api, ALICE))
        box_api.add_file("file-4", "new.txt", ALICE)
        box_api.add_event("UPLOAD", item_source(box_api, "file-4"), created_by=mini(box_api, ALICE))
        gone = item_source(box_api, "file-b")
        box_api.items.pop("file-b")
        box_api.add_event("DELETE", gone, created_by=mini(box_api, BOB))
        box_api.add_event("EDIT_USER", mini(box_api, CAROL), created_by={"type": "user", "id": SERVICE_ACCOUNT_ID})
        box_api.add_event("DOWNLOAD", item_source(box_api, "file-2"), created_by=mini(box_api, CAROL))
        db.fail_write_for.add("file-3")

        await connector.run_sync()

        assert leaks(scanned(caplog)) == []
        by_message = {r.getMessage(): r for r in caplog.records}
        # Removals are applied as their page is read (the user's and the group's), and each change is read back.
        revoked = [r for r in caplog.records if r.getMessage() == "box.events.revoked_on_read"]
        assert {(r.item_id, r.principal_type) for r in revoked} == {("fold-1", "USER"), ("fold-1", "GROUP")}
        assert by_message["box.owner_files.sync_failed"].source_user_id == ALICE
        assert by_message["box.shared_with_me.failed"].source_user_id == CAROL
        assert "file-b" not in db.records


def clash(email: str) -> str:
    """A store driver's text for a write that clashed: it quotes the clashing value (neo4j_client.describe_neo4j_error)."""
    return f"Node(17) already exists with label `User` and property `email` = '{email}'"


class TestNoEmailInFailureLines:
    """Each catch-all that a store's error reaches, with an error text that quotes an address. The connector logs its
    class, never its text."""

    async def test_the_walks_write_catch_all(self, box_api, db, checkpoints, caplog) -> None:
        caplog.set_level(logging.DEBUG)
        enterprise(box_api, db)
        db.fail_write_for.add("file-2")
        db.write_error_text = clash("alice@acme.test")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert leaks(scanned(caplog)) == []
        assert [r for r in caplog.records if r.getMessage() == "box.walk.write_failed"], "the catch-all was not reached"

    async def test_an_account_whose_root_folder_cannot_be_read(self, box_api, db, checkpoints, caplog) -> None:
        caplog.set_level(logging.DEBUG)
        enterprise(box_api, db)
        box_api.fail("GET", "/2.0/folders/0", 503, times=20, as_user=BOB)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert leaks(scanned(caplog)) == []
        failed = [r for r in caplog.records if r.getMessage().startswith("Could not fetch a Box account's root folder")]
        assert failed and {r.source_user_id for r in failed} == {BOB}, "the root folder's failure line was not reached"

    async def test_the_restore_walks_catch_all(self, box_api, db, checkpoints, caplog, monkeypatch) -> None:
        """An account linked anew is walked as itself; a failure that gets out of that walk is logged by its class."""
        from app.connectors.sources.box import walk as box_walk

        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_user("u-dan", "dan@acme.test", "Dan")
        db.active_emails.add("dan@acme.test")
        # Built here, not in the raising line: the stack a failure line keeps shows that line's source.
        error_text = clash("dan@acme.test")
        real_run = box_walk.BoxWalk.run

        async def run(walk: Any, discover: Any = None, **options: Any) -> Any:  # noqa: ANN401
            if options.get("as_seer"):
                raise RuntimeError(error_text)
            return await real_run(walk, discover, **options)

        monkeypatch.setattr(box_walk.BoxWalk, "run", run)
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        await connector.run_sync()

        assert leaks(scanned(caplog)) == []
        assert [r for r in caplog.records if r.getMessage() == "box.user_walk.failed"], "the catch-all was not reached"

    async def test_both_shared_with_me_catch_alls(self, box_api, db, checkpoints, caplog) -> None:
        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        # A file and a folder holding a file newly shared with Carol; only her own "Shared with me" writes fail.
        box_api.add_file("file-x", "x.txt", ALICE)
        box_api.add_folder("fold-y", "Shared", ALICE)
        box_api.add_file("file-y", "inside.txt", ALICE, parent="fold-y")
        for item_id in ("file-x", "fold-y"):
            collab_id = box_api.collaborate(item_id, CAROL)
            box_api.add_event("COLLABORATION_INVITE", collab_source(box_api, item_id, {"user_id": CAROL, "user_name": "Carol"}),
                              created_by=mini(box_api, ALICE), additional_details={"collab_id": collab_id, "role": "Viewer"})
        db.fail_shared_with_me_writes = True
        db.write_error_text = clash("carol@acme.test")
        # The event path links only the shared folder, not what it holds, so a failure inside one item's read is a raise there.
        process = connector._process_box_entry

        async def raising(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if kwargs.get("user_id") == CAROL and (kwargs.get("entry") or {}).get("id") == "fold-y":
                raise RuntimeError(db.write_error_text)
            return await process(*args, **kwargs)

        connector._process_box_entry = raising
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        await connector.run_sync()

        assert leaks(scanned(caplog)) == []
        reached = {r.getMessage() for r in caplog.records}
        assert {"box.shared_with_me.item_failed", "box.shared_with_me.failed"} <= reached

    async def test_an_entry_without_a_name_is_skipped_without_printing_it(self, box_api, db, checkpoints, caplog) -> None:
        caplog.set_level(logging.DEBUG)
        enterprise(box_api, db)
        box_api.add_file("file-n", "", ALICE)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert "file-n" not in db.records
        assert leaks(scanned(caplog)) == []

    async def test_a_re_read_whose_write_fails(self, box_api, db, checkpoints, caplog) -> None:
        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.items["file-2"].update(etag="9")
        box_api.add_event("EDIT", item_source(box_api, "file-2"), created_by=mini(box_api, ALICE))
        db.fail_write_for.add("file-2")
        db.write_error_text = clash("alice@acme.test")
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        await connector.run_sync()

        assert leaks(scanned(caplog)) == []
        assert [r for r in caplog.records if r.getMessage() == "box.owner_files.sync_failed"], "not reached"

    async def test_a_user_refresh_whose_write_fails(self, box_api, db, checkpoints, caplog, monkeypatch) -> None:
        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()

        # Built here, not in the raising line: the stack a failure line keeps shows that line's source.
        error_text = clash("bob@acme.test")

        async def refused(users: list[Any]) -> None:
            raise RuntimeError(error_text)

        monkeypatch.setattr(db, "on_new_app_users", refused)
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        await connector.run_sync()

        assert leaks(scanned(caplog)) == []
        assert [r for r in caplog.records if r.getMessage() == "box.incremental.refresh_failed"], "not reached"

    async def test_a_lookup_by_email_that_fails(self, box_api, db, checkpoints, caplog, monkeypatch) -> None:
        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()

        async def refused(email: str, connector_id: str) -> None:
            # PostgreSQL's driver quotes the parameter it could not take: here the address looked up.
            raise RuntimeError(f"invalid input value for parameter $email: '{email}'")

        monkeypatch.setattr(db, "get_app_user_by_email", refused)
        collab_id = box_api.collaborate("file-1", CAROL)
        box_api.add_event("COLLABORATION_INVITE", collab_source(box_api, "file-1", {"user_id": CAROL, "user_name": "Carol"}),
                          created_by=mini(box_api, ALICE), additional_details={"collab_id": collab_id, "role": "Viewer"})
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        await connector.run_sync()

        assert leaks(scanned(caplog)) == []
        assert [r for r in caplog.records if r.getMessage() == "box.app_users.lookup_failed"], "not reached"


class TestNoFileNameInTheLog:
    async def test_a_file_moved_to_trash_is_removed_by_its_id(self, box_api, db, checkpoints, caplog) -> None:
        """A file's name is content: the line that says it was removed names it by its Box id."""
        box_api.add_user(ALICE, "alice@acme.test", "Alice")
        db.active_emails.add("alice@acme.test")
        box_api.add_file("file-2", "notes.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        gone = item_source(box_api, "file-2")
        box_api.trash("file-2")
        box_api.add_event("DELETE", gone, created_by=mini(box_api, ALICE))
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        await connector.run_sync()

        assert "file-2" not in db.records or not db.live("file-2")
        removed = [r for r in scanned(caplog) if "Removed" in r.getMessage()]
        assert removed and all(getattr(r, "item_id", None) == "file-2" for r in removed)
        assert_not_logged(scanned(caplog), "notes.txt")
