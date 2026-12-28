"""Box incremental sync over the enterprise event stream, against a fake Box API.

Each test first runs a full sync (which anchors the stream cursor), then stages
events and runs the connector again, which takes the incremental path because
the cursor is fresh. The Box SDK underneath is real; its retry waits are recorded.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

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
    token_age,
)
from box_walk_worlds import runner_graph

from app.config.constants.arangodb import AppStatus
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync import sync_dispatcher
from app.connectors.core.sync.sync_dispatcher import SubmitResult
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.box import events as box_events
from app.connectors.sources.box.governor import SERVER_BACKOFF
from app.services.notification.types import NotificationType

if TYPE_CHECKING:
    from app.connectors.core.sync.sync_dispatcher import SyncSpec
    from app.connectors.sources.box.connector import BoxConnector

# Tries for a call Box answers with a 5xx: the governor's 1, 4 and 16 s backoffs, then the error.
SERVER_TRIES = len(SERVER_BACKOFF) + 1

ALICE, BOB = "u-alice", "u-bob"
ALICE_EMAIL, BOB_EMAIL = "alice@acme.test", "bob@acme.test"


def enterprise(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    api.add_user(ALICE, ALICE_EMAIL, "Alice")
    api.add_user(BOB, BOB_EMAIL, "Bob")
    db.active_emails.update({ALICE_EMAIL, BOB_EMAIL})


def item_event(item_id: str, item_type: str = "file", owner: str = ALICE) -> dict[str, Any]:
    return {"item_type": item_type, "item_id": item_id, "item_name": item_id, "owned_by": {"type": "user", "id": owner}}


def collab_event_source(api: FakeBoxApi, item_id: str, user_id: str, collab_id: str) -> dict[str, Any]:
    return {
        "type": "collaboration", "id": collab_id,
        "item": {"type": api.items[item_id]["type"], "id": item_id},
        "accessible_by": {"type": "user", "id": user_id, "login": api.users[user_id]["login"]},
    }


def by(user_id: str, api: FakeBoxApi) -> dict[str, Any]:
    return {"type": "user", "id": user_id, "login": api.users[user_id]["login"]}


async def synced_connector(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    return connector


async def run_refused(connector: BoxConnector) -> None:
    """A run Box refuses the app's sign-in in: it fails, with what the admin has to do."""
    with pytest.raises(ReconnectRequiredError, match="Box Admin Console"):
        await connector.run_sync()


def pending_marks(checkpoints: FakeCheckpointStore, store: FakeConfigService | None = None) -> list[str]:
    """The changes the stream named that are not applied yet, kept in KV until they are."""
    kv = store.kv if store is not None else checkpoints.kv
    value = kv.get(f"/services/connectors/{CONNECTOR_ID}/box/marks") or {}
    return sorted(f"{m['kind']}:{m['id']}" for m in value.get("marks") or [])


def stream_position(checkpoints: FakeCheckpointStore) -> str | None:
    """Where the stream goes on from: v1's cursor, or v2's position while a narrowing change is pending."""
    v1 = checkpoints.cursor()
    if v1 and v1.get("cursor"):
        return v1["cursor"]
    for key, value in checkpoints.sync_points.items():
        if key.endswith("/records/event_stream_cursor_v2"):
            return value.get("position") or None
    return None


def full_walks(api: FakeBoxApi) -> int:
    return len([r for r in api.calls("GET", f"/2.0/folders/{ROOT_ID}/items") if r.as_user == ALICE])


class TestCursor:
    async def test_new_events_are_applied_and_the_cursor_moves_to_the_stream_head(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))

        await connector.run_sync()

        assert full_walks(box_api) == 1
        assert "file-1" in db.records
        assert box_api.calls("GET", "/2.0/files/file-1")[0].as_user == ALICE
        assert checkpoints.cursor()["cursor"] == box_api.stream_head == "1"

    async def test_a_cursor_older_than_box_keeps_events_triggers_a_full_sync(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        old = datetime.now(timezone.utc) - timedelta(days=15)
        checkpoints.cursor()["cursor_updated_at"] = int(old.timestamp() * 1000)

        await connector.run_sync()

        assert full_walks(box_api) == 2
        assert checkpoints.cursor()["cursor_updated_at"] > int(old.timestamp() * 1000)

    async def test_a_full_sync_starts_the_retry_count_afresh(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        old = datetime.now(timezone.utc) - timedelta(days=15)
        checkpoints.cursor().update(cursor_updated_at=int(old.timestamp() * 1000), held_attempts=4)

        await connector.run_sync()

        assert full_walks(box_api) == 2
        assert checkpoints.cursor()["held_attempts"] == 0

    async def test_a_failed_group_refresh_holds_the_batch_until_the_group_is_stored(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_group("g-new", "New team", (BOB,))
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.collaborate("file-1", "g-new", kind="group")
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        before = checkpoints.cursor()["cursor"]
        box_api.fail("GET", "/2.0/groups", 503, times=5)

        await connector.run_sync()

        # The page's marks are stored and the position moves on; a read written without the group would drop its
        # grant, so the mark waits for a complete group list.
        assert "g-new" not in db.access("file-1")
        assert checkpoints.cursor()["cursor"] == box_api.stream_head != before
        assert pending_marks(checkpoints) == ["item:file-1"]

        await connector.run_sync()

        assert "g-new" in db.access("file-1")
        assert checkpoints.cursor()["cursor"] == box_api.stream_head
        assert pending_marks(checkpoints) == []

    async def test_a_refresh_that_raises_holds_an_id_only_grant(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        collab_id = box_api.collaborate("file-1", BOB)
        box_api.add_event(
            "COLLABORATION_INVITE",
            {"type": "collaboration", "id": collab_id, "item": {"type": "file", "id": "file-1"}, "accessible_by": {"type": "user", "id": BOB}},
            created_by=by(ALICE, box_api),
        )
        before = checkpoints.cursor()["cursor"]
        db.failing.add("on_new_app_users")

        await connector.run_sync()

        assert checkpoints.cursor()["cursor"] == before

        db.failing.clear()
        await connector.run_sync()

        assert db.records["file-1"].shared_with_me_record_group_ids == [f"0S:{BOB_EMAIL}"]
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_refused_user_list_holds_the_cursor_until_it_can_be_read(self, box_api, db, checkpoints, caplog) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        collab_id = box_api.collaborate("file-1", BOB)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.collaborations["file-1"].clear()
        box_api.add_event(
            "COLLABORATION_REMOVE",
            {"type": "collaboration", "id": collab_id, "item": {"type": "file", "id": "file-1"}, "accessible_by": {"type": "user", "id": BOB}},
        )
        before = dict(checkpoints.cursor())
        box_api.fail("GET", "/2.0/users", 403, times=6)

        for _ in range(6):
            caplog.clear()
            with caplog.at_level(logging.ERROR, logger="test.box"):
                told = await run_failed(connector)
            assert "'Manage users' scope" in caplog.text
            # The run fails, and its owner is told which scope to turn on.
            assert "'Manage users' scope" in told and "HTTP 403" in told

        assert checkpoints.cursor() == before
        assert BOB_EMAIL in db.access("file-1")

        await connector.run_sync()

        assert BOB_EMAIL not in db.access("file-1")
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_after_giving_up_on_a_failed_refresh_the_run_stops_at_that_page(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.page_cap["/2.0/events"] = 1
        for n in (1, 2):
            box_api.add_group(f"g-{n}", f"Team {n}", (BOB,))
            box_api.add_file(f"file-{n}", f"new-{n}.pdf", ALICE)
            box_api.collaborate(f"file-{n}", f"g-{n}", kind="group")
            box_api.add_event("UPLOAD", item_event(f"file-{n}"), created_by=by(ALICE, box_api))
        second_event = str(int(box_api.stream_head) - 1)
        box_api.fail("GET", "/2.0/groups", 503, times=5 * SERVER_TRIES)

        for _ in range(5):
            await connector.run_sync()

        # Every page is read and its marks stored; none is applied while the group list cannot be read.
        assert not {"g-1", "g-2"} & (db.access("file-1") | db.access("file-2"))
        assert checkpoints.cursor()["cursor"] == box_api.stream_head != second_event
        assert pending_marks(checkpoints) == ["item:file-1", "item:file-2"]

        await connector.run_sync()

        assert "g-1" in db.access("file-1") and "g-2" in db.access("file-2")
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_failed_event_page_leaves_the_cursor_where_it_was(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        before = checkpoints.cursor()["cursor"]
        box_api.fail("GET", "/2.0/events", 503, times=10)

        told = await run_incomplete(connector)

        assert sdk_sleeps == list(SERVER_BACKOFF)
        assert checkpoints.cursor()["cursor"] == before
        assert "file-1" not in db.records
        # Not a success: the changes since the last sync were not read, and the owner is told so.
        assert "event stream could not be read" in told and "HTTP 503" in told

    async def test_an_event_batch_that_crashes_leaves_the_cursor_where_it_was(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        collab_id = box_api.collaborate("file-1", BOB)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_event("COLLABORATION_REMOVE", collab_event_source(box_api, "file-1", BOB, collab_id))
        before = stream_position(checkpoints)
        db.fail_lookup_for.add("file-1")

        await connector.run_sync()

        # The removal is applied when its page is read (Bob's own grant goes), and the read that would confirm it
        # waits in KV; the stream moves on, under v2 while that narrowing change is pending.
        assert BOB_EMAIL not in db.access("file-1")
        assert pending_marks(checkpoints) == ["item:file-1"]
        assert checkpoints.cursor() is None and stream_position(checkpoints) == box_api.stream_head != before

        db.fail_lookup_for.clear()
        await connector.run_sync()

        # Box still lists Bob: the read writes what Box shows, whatever the event said.
        assert BOB_EMAIL in db.access("file-1")
        assert pending_marks(checkpoints) == [] and checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_changed_file_box_would_not_return_holds_the_cursor_for_a_retry(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        before = checkpoints.cursor()["cursor"]
        box_api.fail("GET", "/2.0/files/file-1", 503, times=5)

        await connector.run_sync()

        # The item that failed does not hold the stream; its mark is read again next run.
        assert "file-1" not in db.records
        assert checkpoints.cursor()["cursor"] == box_api.stream_head != before
        assert pending_marks(checkpoints) == ["item:file-1"]

        await connector.run_sync()

        assert "file-1" in db.records
        assert checkpoints.cursor()["cursor"] == box_api.stream_head
        assert pending_marks(checkpoints) == []

    async def test_a_new_file_that_keeps_failing_stays_owed_and_the_admin_is_told_once(self, box_api, db, checkpoints) -> None:
        """An upload whose read fails run after run is never dropped: it is read again every run, the admin is told
        once at the fifth failed run, and it comes in as soon as Box answers."""
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        connector.notify = AsyncMock()
        box_api.add_file("file-1", "stuck.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        before = checkpoints.cursor()["cursor"]
        box_api.fail("GET", "/2.0/files/file-1", 503, times=1000)

        for run in range(1, 8):
            await connector.run_sync()
            # The stream moved on at the first run; the mark is read again each run.
            assert checkpoints.cursor()["cursor"] == box_api.stream_head != before
            assert pending_marks(checkpoints) == ["item:file-1"], run
            told = [c.kwargs for c in connector.notify.await_args_list if "could not be read" in c.kwargs["title"]]
            assert len(told) == (1 if run >= 5 else 0), run
        assert "after 5 syncs" in told[0]["message"] and told[0]["type"] == NotificationType.CONNECTOR_WARNING
        assert [i.code for i in connector.last_action_items or [] if i.code == "box_changes_unread"] == ["box_changes_unread"]

        box_api.faults.clear()
        await connector.run_sync()

        assert "file-1" in db.records and pending_marks(checkpoints) == []
        assert not [i for i in connector.last_action_items or [] if i.code == "box_changes_unread"]

    async def test_stuck_marks_are_read_within_the_run_budget_and_spaced_out(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """Uploads whose reads never succeed cost a bounded number of calls a run, whatever their number: after the
        fifth failed run at most the budget of them is read a run, the longest waiting first, so each still gets its
        turn."""
        monkeypatch.setattr(box_events, "STUCK_READS_PER_RUN", 2)
        box_api.add_user(ALICE, ALICE_EMAIL)
        db.active_emails.add(ALICE_EMAIL)
        connector = await synced_connector(box_api, db, checkpoints)
        connector.notify = AsyncMock()
        before = len(box_api.requests)
        await connector.run_sync()
        quiet = len(box_api.requests) - before
        stuck = [f"s-{n}" for n in range(5)]
        for item in stuck:
            box_api.add_file(item, f"{item}.pdf", ALICE)
            box_api.add_event("UPLOAD", item_event(item), created_by=by(ALICE, box_api))
            box_api.fail("GET", f"/2.0/files/{item}", 503, times=100000)

        read, calls = [], []
        for _ in range(12):
            before = len(box_api.requests)
            await connector.run_sync()
            calls.append(len(box_api.requests) - before)
            read.append({r.path.rsplit("/", 1)[1] for r in box_api.requests[before:] if r.path.startswith("/2.0/files/s-")})

        assert read[:5] == [set(stuck)] * 5
        assert all(len(r) <= 2 for r in read[5:]), read
        assert set().union(*read[5:]) == set(stuck), "each stuck upload still gets its turn"
        assert max(calls[5:]) <= quiet + 2 * SERVER_TRIES + 2, calls
        assert pending_marks(checkpoints) == sorted(f"item:{i}" for i in stuck)

    async def test_a_stuck_upload_is_tried_less_often_then_its_owner_is_walked(
        self, box_api, db, checkpoints, monkeypatch, governor_clock,
    ) -> None:
        """Tried every run up to the fifth failure, then 1, 2, 4 runs apart; at the attempt limit its owner's content is
        walked instead, which writes it, and no mark is left."""
        monkeypatch.setattr(box_events, "STUCK_ATTEMPTS_BEFORE_WALK", 8)
        box_api.add_user(ALICE, ALICE_EMAIL)
        db.active_emails.add(ALICE_EMAIL)
        connector = await synced_connector(box_api, db, checkpoints)
        connector.notify = AsyncMock()
        box_api.add_file("s-0", "stuck.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("s-0"), created_by=by(ALICE, box_api))
        box_api.fail("GET", "/2.0/files/s-0", 503, times=100000)

        tried = []
        for run in range(1, 13):
            before = len(box_api.requests)
            await connector.run_sync()
            if any(r.path == "/2.0/files/s-0" for r in box_api.requests[before:]):
                tried.append(run)

        assert tried == [1, 2, 3, 4, 5, 6, 8, 12]
        assert pending_marks(checkpoints) == [f"owner:{ALICE}"] and "s-0" not in db.records

        governor_clock.now += 3600  # past the cool-down of the breaker the 503s opened for Alice
        await connector.run_sync()

        assert "s-0" in db.records and pending_marks(checkpoints) == []
        assert any(r.path == "/2.0/folders/0/items" and r.as_user == ALICE for r in box_api.requests[-20:])

    async def test_an_upload_whose_second_collaborator_page_fails_is_granted_on_the_retry(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.default_page = box_api.max_page = 2
        for n in range(3):
            box_api.add_user(f"u-{n}", f"user{n}@acme.test")
        box_api.add_file("file-1", "new.pdf", ALICE)
        for n in range(3):
            box_api.collaborate("file-1", f"u-{n}")
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        before = checkpoints.cursor()["cursor"]
        box_api.fail("GET", "/2.0/files/file-1/collaborations", 503, times=5, query={"marker": "2"})

        await connector.run_sync()

        assert checkpoints.cursor()["cursor"] == box_api.stream_head != before
        assert pending_marks(checkpoints) == ["item:file-1"]

        await connector.run_sync()

        assert db.access("file-1") == {"user0@acme.test", "user1@acme.test", "user2@acme.test"}
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_box_error_is_logged_without_the_access_token(self, box_api, db, checkpoints, caplog) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/events", 503, times=10)

        with caplog.at_level(logging.DEBUG, logger="test.box"):
            await connector.run_sync()

        assert "box.incremental.poll_failed" in caplog.text
        assert "tok-1" not in caplog.text and "Bearer" not in caplog.text

    async def test_a_webhook_with_an_unreadable_cursor_does_not_skip_to_now(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        saved = dict(checkpoints.cursor())
        polls_before = len(box_api.calls("GET", "/2.0/events"))
        checkpoints.fail_reads = True

        await connector.run_incremental_sync()

        assert len(box_api.calls("GET", "/2.0/events")) == polls_before
        assert checkpoints.cursor() == saved


class TestTokenExpiry:
    async def test_token_expiry_mid_run(self, box_api, db, checkpoints, monkeypatch) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        cursor = dict(checkpoints.cursor())
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        # Box drops the ten-minute-old token while the run reads the uploaded file as its owner.
        token_age(monkeypatch, 600)
        box_api.expire_on("GET", "/2.0/files/file-1")

        await connector.run_sync()

        assert "file-1" in db.records
        assert checkpoints.cursor()["cursor"] != cursor["cursor"]
        assert [(r.as_user, r.token) for r in box_api.calls("GET", "/2.0/files/file-1")] == [(ALICE, "tok-1"), (ALICE, "tok-2")]
        # One new token, asked for as the app: a refresh through the user's view would send As-User to Box's token URL.
        assert [r.as_user for r in box_api.calls("POST", "/oauth2/token")] == [None, None]

    @pytest.mark.parametrize("refusal", ["tokens rejected", "token request refused"])
    async def test_a_second_401_ends_the_run_with_a_notice_and_keeps_the_cursor(
        self, box_api, db, checkpoints, monkeypatch, refusal
    ) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        cursor = dict(checkpoints.cursor())
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        connector.notify = AsyncMock()
        token_age(monkeypatch, 600)
        box_api.expire("tok-1")
        if refusal == "tokens rejected":
            box_api.refuse_tokens = True
        else:
            box_api.fail("POST", "/oauth2/token", 400, times=10)
        before = len(box_api.requests)

        await run_refused(connector)

        assert "file-1" not in db.records
        assert checkpoints.cursor() == cursor
        connector.notify.assert_awaited_once()
        assert connector.notify.await_args.kwargs["type"] == NotificationType.CONNECTOR_AUTH_ERROR
        # The run stopped at the user list: one refused call, one new token asked for, and nothing after.
        assert [r.path for r in box_api.requests[before:]][-1] in ("/2.0/users", "/oauth2/token")
        assert not [r for r in box_api.requests[before:] if r.path.startswith(("/2.0/events", "/2.0/groups", "/2.0/files"))]

    @pytest.mark.parametrize("token_minutes", [0, 10])
    async def test_box_refusing_the_app_mid_walk_ends_the_full_sync_with_a_notice(
        self, box_api, db, checkpoints, monkeypatch, token_minutes
    ) -> None:
        """Box shuts the app out from the second user's root listing on, with the token it holds just issued or
        ten minutes old: the run stops at its next step, tells the admin once and saves no cursor."""
        for n in range(5):
            user = f"u-{n}"
            box_api.add_user(user, f"{user}@acme.test")
            db.active_emails.add(f"{user}@acme.test")
            for k in range(3):
                box_api.add_folder(f"{user}-d{k}", f"Folder {k}", user)
                for j in range(3):
                    box_api.add_file(f"{user}-d{k}-f{j}", f"file-{j}.txt", user, parent=f"{user}-d{k}")
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        box_api.refuse_app_from("GET", f"/2.0/folders/{ROOT_ID}/items", "u-1",
                                then=(lambda: token_age(monkeypatch, token_minutes * 60)) if token_minutes else None)

        await run_refused(connector)

        assert box_api.refused_at is not None
        assert connector._read_complete is False and checkpoints.cursor() is None
        connector.notify.assert_awaited_once()
        assert connector.notify.await_args.kwargs["type"] == NotificationType.CONNECTOR_AUTH_ERROR
        assert len(box_api.requests) - box_api.refused_at <= 12

    async def test_box_refusing_the_app_at_the_events_read_keeps_the_cursor_and_notifies(
        self, box_api, db, checkpoints
    ) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        cursor = dict(checkpoints.cursor())
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        connector.notify = AsyncMock()
        box_api.refuse_app_from("GET", "/2.0/events")

        await run_refused(connector)

        assert checkpoints.cursor() == cursor and "file-1" not in db.records
        connector.notify.assert_awaited_once()
        assert len(box_api.requests) - box_api.refused_at <= 3

    @pytest.mark.parametrize("full", [False, True], ids=["incremental", "full"])
    async def test_a_run_box_refused_the_app_in_is_stored_as_failed(self, box_api, db, checkpoints, full) -> None:
        """The platform stores a run that returns as succeeded or partial, and starts its count of failed syncs again."""
        enterprise(box_api, db)
        connector = await ready_connector(db, checkpoints)
        if not full:
            await connector.run_sync()
        connector.notify = AsyncMock()
        graph = runner_graph(db)
        box_api.refuse_app_from("GET", "/2.0/users")

        with pytest.raises(ReconnectRequiredError):
            await run_sync_task(
                connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"),
                start_status=(AppStatus.FULL_SYNCING if full else AppStatus.SYNCING).value,
            )

        ended = [c.args[2] for c in graph.update_node.await_args_list if ConnectorStateKeys.LAST_SYNC_OUTCOME in c.args[2]]
        assert [e[ConnectorStateKeys.LAST_SYNC_OUTCOME] for e in ended] == ["failed"]
        assert ended[0][ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW] == 1
        connector.notify.assert_awaited_once()

    async def test_a_refusal_at_the_last_read_of_a_run_is_told_and_fails_it(self, box_api, db, checkpoints) -> None:
        """No step after the share history's replay checks for a refusal in an incremental run."""
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        await connector.box_cursor_sync_point.update_sync_point(
            connector.SHARE_HISTORY_KEY, {"position": "0", "pending": True},
        )
        connector.notify = AsyncMock()
        box_api.fail("GET", "/2.0/events", 401, times=10, query={"stream_type": "admin_logs"})

        await run_refused(connector)

        connector.notify.assert_awaited_once()
        assert connector.notify.await_args.kwargs["type"] == NotificationType.CONNECTOR_AUTH_ERROR

    async def test_a_refused_sign_in_does_not_stop_the_next_run_on_the_same_connector(
        self, box_api, db, checkpoints
    ) -> None:
        """The platform keeps one connector across runs: once the admin lets the app in again, its next run goes
        through, with no second notice."""
        enterprise(box_api, db)
        box_api.add_file("f-bob", "bob.txt", BOB)
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        box_api.refuse_app_from("GET", f"/2.0/folders/{ROOT_ID}/items", BOB)

        await run_refused(connector)

        assert connector.notify.await_count == 1 and checkpoints.cursor() is None
        box_api.refuse_tokens = False

        await connector.run_sync()

        assert connector.notify.await_count == 1
        assert "f-bob" in db.records and checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_refused_sign_in_does_not_stop_the_next_incremental_run_called_on_its_own(
        self, box_api, db, checkpoints
    ) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        cursor = dict(checkpoints.cursor())
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        connector.notify = AsyncMock()
        box_api.refuse_app_from("GET", "/2.0/events")

        with pytest.raises(ReconnectRequiredError):
            await connector.run_incremental_sync()

        assert connector.notify.await_count == 1 and checkpoints.cursor() == cursor
        box_api.refuse_tokens = False

        await connector.run_incremental_sync()

        assert connector.notify.await_count == 1
        assert "file-1" in db.records and checkpoints.cursor()["cursor"] == box_api.stream_head


def shut_out_from(
    api: FakeBoxApi, monkeypatch: pytest.MonkeyPatch, method: str, path: str, as_user: str | None = None
) -> None:
    """From this request on, Box rejects the token the app holds and refuses to issue it another. The token is ten
    minutes old by then, so even a call under As-User reads as the app refused, not as a deactivated user."""

    def then() -> None:
        token_age(monkeypatch, 600)
        api.fail("POST", "/oauth2/token", 400, times=10_000)

    api.refuse_app_from(method, path, as_user, then=then)


def after_the_refusal(api: FakeBoxApi) -> list[str]:
    assert api.refused_at is not None, "Box never refused the app"
    return [r.path for r in api.requests[api.refused_at + 1:]]


def users(api: FakeBoxApi, db: FakeBoxRecordsDb, count: int) -> list[str]:
    ids = [f"u-{n}" for n in range(count)]
    for user_id in ids:
        api.add_user(user_id, f"{user_id}@acme.test")
        db.active_emails.add(f"{user_id}@acme.test")
        api.add_file(f"{user_id}-f", "file.txt", user_id)
    return ids


class TestARefusalStopsEachPass:
    """Box refuses the app partway through a pass that has twenty more items to read. Each pass stops at once: the
    refused call and its one token request are the last requests of the run, and the admin is told once."""

    async def test_the_group_pass(self, box_api, db, checkpoints, monkeypatch) -> None:
        member = users(box_api, db, 1)[0]
        for n in range(20):
            box_api.add_group(f"g-{n}", f"Team {n}", (member,))
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        shut_out_from(box_api, monkeypatch, "GET", "/2.0/groups/g-1/memberships")

        await run_refused(connector)

        assert after_the_refusal(box_api) == ["/oauth2/token"]
        connector.notify.assert_awaited_once()
        assert checkpoints.cursor() is None

    async def test_the_drive_pass(self, box_api, db, checkpoints, monkeypatch) -> None:
        users(box_api, db, 20)
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        shut_out_from(box_api, monkeypatch, "GET", f"/2.0/folders/{ROOT_ID}", "u-1")

        await run_refused(connector)

        assert after_the_refusal(box_api) == ["/oauth2/token"]
        connector.notify.assert_awaited_once()
        assert checkpoints.cursor() is None

    async def test_a_walk_into_the_folders_left(self, box_api, db, checkpoints, monkeypatch) -> None:
        user = users(box_api, db, 1)[0]
        for n in range(20):
            box_api.add_folder(f"d-{n}", f"Folder {n}", user)
            box_api.add_file(f"d-{n}-f", "file.txt", user, parent=f"d-{n}")
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        shut_out_from(box_api, monkeypatch, "GET", "/2.0/folders/d-1/items", user)

        await run_refused(connector)

        assert after_the_refusal(box_api) == ["/oauth2/token"]
        listed = [r.path for r in box_api.requests if r.path.startswith("/2.0/folders/d-") and r.path.endswith("/items")]
        assert listed == ["/2.0/folders/d-0/items", "/2.0/folders/d-1/items"]
        connector.notify.assert_awaited_once()

    async def test_the_walk_of_the_users_left(self, box_api, db, checkpoints, monkeypatch) -> None:
        users(box_api, db, 20)
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        shut_out_from(box_api, monkeypatch, "GET", f"/2.0/folders/{ROOT_ID}/items", "u-1")

        await run_refused(connector)

        # The walk reads each user's root first: after the refused one, no other user's is read.
        assert [r.as_user for r in box_api.calls("GET", f"/2.0/folders/{ROOT_ID}/items")] == ["u-0", "u-1"]
        assert after_the_refusal(box_api) == ["/oauth2/token"]
        connector.notify.assert_awaited_once()

    async def test_an_event_batch(self, box_api, db, checkpoints, monkeypatch) -> None:
        enterprise(box_api, db)
        grantees = users(box_api, db, 20)
        connector = await synced_connector(box_api, db, checkpoints)
        cursor = dict(checkpoints.cursor())
        for n, grantee in enumerate(grantees):
            box_api.add_file(f"shared-{n}", f"shared-{n}.txt", ALICE)
            share_by_id(box_api, f"shared-{n}", grantee)
        connector.notify = AsyncMock()
        # The event path reads no user per event; Box refuses the app at the batch's first item read instead.
        shut_out_from(box_api, monkeypatch, "GET", "/2.0/files/shared-0", ALICE)

        await run_refused(connector)

        assert after_the_refusal(box_api) == ["/oauth2/token"]
        connector.notify.assert_awaited_once()
        # The batch's marks are stored before the stream moves past it, so none is lost.
        assert checkpoints.cursor()["cursor"] == box_api.stream_head != cursor["cursor"]
        assert pending_marks(checkpoints) == sorted(f"item:shared-{n}" for n in range(20))

    async def test_the_changes_of_a_batch_read_to_its_end(self, box_api, db, checkpoints, monkeypatch) -> None:
        """Box refuses the app at the batch's first item read: no other read is made, the delete was applied when its
        page was read, and the next run, with the app let in again, applies the rest of the batch."""
        enterprise(box_api, db)
        box_api.add_file("f-old", "old.txt", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        cursor = dict(checkpoints.cursor())
        del box_api.items["f-old"]
        box_api.add_event("DELETE", item_event("f-old"), created_by=by(ALICE, box_api))
        for n in range(10):
            box_api.add_file(f"f-{n}", f"new-{n}.txt", ALICE)
            box_api.add_event("UPLOAD", item_event(f"f-{n}"), created_by=by(ALICE, box_api))
        box_api.add_file("f-shared", "shared.txt", ALICE)
        share_by_id(box_api, "f-shared", BOB)
        connector.notify = AsyncMock()
        shut_out_from(box_api, monkeypatch, "GET", "/2.0/files/f-0", ALICE)

        await run_refused(connector)

        assert after_the_refusal(box_api) == ["/oauth2/token"]
        assert "f-old" not in db.records and not any(f"f-{n}" in db.records for n in range(10))
        assert checkpoints.cursor()["cursor"] == box_api.stream_head != cursor["cursor"]
        assert len(pending_marks(checkpoints)) == 11
        connector.notify.assert_awaited_once()
        box_api.faults.clear()
        box_api.refuse_tokens = False

        await connector.run_sync()

        assert "f-old" not in db.records and all(f"f-{n}" in db.records for n in range(10))
        assert "f-shared" in db.readable(BOB_EMAIL) and pending_marks(checkpoints) == []
        assert checkpoints.cursor()["cursor"] == box_api.stream_head


def share_by_id(api: FakeBoxApi, item_id: str, user_id: str) -> None:
    """Alice shares the item with a user, in an event that names the user by id alone, so it is looked up in Box."""
    collab_id = api.collaborate(item_id, user_id)
    api.add_event(
        "COLLABORATION_INVITE",
        {"type": "collaboration", "id": collab_id, "item": {"type": "file", "id": item_id},
         "accessible_by": {"type": "user", "id": user_id}},
        created_by=by(ALICE, api),
    )


KEPT_ID_PATH = f"/services/connectors/{CONNECTOR_ID}/box_service_account"
THIS_APP = {"clientId": "cid", "enterpriseId": "ent-1"}
COLLABS_OF_ALICE = "/2.0/files/f-alice/collaborations"
# The platform keeps one connector across runs; an external sync executor builds a new one for each.
EACH_RUN = pytest.mark.parametrize("new_each_run", [False, True], ids=["one connector", "a new connector each run"])


def with_the_app_s_own_files(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """Alice and the app's service account, which Box lists among the users, each with a file."""
    enterprise(api, db)
    api.add_user(SERVICE_ACCOUNT_ID, "svc@boxdevedition.com", "PipesHub")
    db.active_emails.add("svc@boxdevedition.com")
    api.add_file("f-app", "app.txt", SERVICE_ACCOUNT_ID)
    api.add_file("f-alice", "alice.txt", ALICE)


def kept_store(user_id: str | None = None) -> FakeConfigService:
    store = FakeConfigService(CONNECTOR_ID, ccg_config())
    if user_id:
        store.values[KEPT_ID_PATH] = {**THIS_APP, "userId": user_id}
    return store


def asked_for_own_id(api: FakeBoxApi, start: int = 0) -> list[int]:
    return [n for n, r in enumerate(api.requests) if n >= start and r.path == "/2.0/users/me"]


class Runs:
    """Sync runs sharing one config store: on one connector, or on a new connector for each run."""

    def __init__(self, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, store: FakeConfigService, *,
                 new_each_run: bool) -> None:
        self.db, self.checkpoints, self.store, self.new_each_run = db, checkpoints, store, new_each_run
        self.connector: BoxConnector | None = None

    async def run(self) -> BoxConnector:
        if self.connector is None or self.new_each_run:
            if self.connector is not None:
                await self.connector.cleanup()
            self.connector = await ready_connector(self.db, self.checkpoints, config_service=self.store)
        await self.connector.run_sync()
        return self.connector


class TestTheAppsOwnId:
    """The app's own Box id is kept between runs rather than asked of Box, and checked with Box again at most once a
    run, when Box refuses As-User for someone the kept id said was not the app."""

    @EACH_RUN
    async def test_two_runs_ask_box_for_it_once(self, box_api, db, checkpoints, new_each_run) -> None:
        with_the_app_s_own_files(box_api, db)
        runs = Runs(db, checkpoints, kept_store(), new_each_run=new_each_run)
        await runs.run()
        # The second run reads a change to each file as its owner, which needs the app's id again.
        for item_id, owner in (("f-app", SERVICE_ACCOUNT_ID), ("f-alice", ALICE)):
            box_api.add_event("UPLOAD", item_event(item_id, owner=owner), created_by=by(owner, box_api))
        before = len(box_api.requests)

        await runs.run()

        assert len(asked_for_own_id(box_api)) == 1
        assert runs.store.values[KEPT_ID_PATH] == {**THIS_APP, "userId": SERVICE_ACCOUNT_ID}
        second_run = box_api.requests[before:]
        assert ("/2.0/files/f-app", None) in [(r.path, r.as_user) for r in second_run]
        assert ("/2.0/files/f-alice", ALICE) in [(r.path, r.as_user) for r in second_run]
        # Box refuses As-User with the app's own id; neither run sent it.
        assert [r.path for r in box_api.requests if r.as_user == SERVICE_ACCOUNT_ID] == []
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    @pytest.mark.parametrize("kept", [
        {"clientId": "another-app", "enterpriseId": "ent-1", "userId": "svc-other"},
        {"clientId": "cid", "enterpriseId": "ent-2", "userId": "svc-other"},
        {"clientId": "cid", "enterpriseId": "ent-1", "userId": " "},
        "svc-other",
    ], ids=["another app", "another enterprise", "blank id", "not a record"])
    async def test_an_id_kept_for_anything_else_is_not_used(self, box_api, db, checkpoints, kept) -> None:
        with_the_app_s_own_files(box_api, db)
        store = kept_store()
        store.values[KEPT_ID_PATH] = kept
        connector = await ready_connector(db, checkpoints, config_service=store)

        await connector.run_sync()

        assert len(asked_for_own_id(box_api)) == 1
        assert store.values[KEPT_ID_PATH] == {**THIS_APP, "userId": SERVICE_ACCOUNT_ID}
        assert "f-app" in db.records
        assert [r.path for r in box_api.requests if r.as_user in (SERVICE_ACCOUNT_ID, "svc-other")] == []

    @EACH_RUN
    async def test_an_id_out_of_date_is_put_right_when_box_refuses_the_app_s_own(
        self, box_api, db, checkpoints, new_each_run
    ) -> None:
        """The app was authorized again and has a new service account: the kept id is someone no longer there."""
        with_the_app_s_own_files(box_api, db)
        runs = Runs(db, checkpoints, kept_store("svc-old"), new_each_run=new_each_run)

        await runs.run()

        asked = asked_for_own_id(box_api)
        assert len(asked) == 1
        assert runs.store.values[KEPT_ID_PATH] == {**THIS_APP, "userId": SERVICE_ACCOUNT_ID}
        # Only the call Box refused went as the app; it settled nothing, so the run kept no cursor.
        assert [r.path for r in box_api.requests[asked[0]:] if r.as_user == SERVICE_ACCOUNT_ID] == []
        assert checkpoints.cursor() is None
        before = len(box_api.requests)

        await runs.run()

        assert len(asked_for_own_id(box_api)) == 1
        assert [r.path for r in box_api.requests[before:] if r.as_user == SERVICE_ACCOUNT_ID] == []
        assert "f-app" in db.records and "f-alice" in db.records
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    @EACH_RUN
    async def test_box_s_own_403_in_every_run_costs_one_question_a_run_and_settles(
        self, box_api, db, checkpoints, new_each_run
    ) -> None:
        """Box truly refuses Alice's collaborator list (a policy on it, say) in every run."""
        with_the_app_s_own_files(box_api, db)
        box_api.fail("GET", COLLABS_OF_ALICE, 403, times=10_000, as_user=ALICE)
        runs = Runs(db, checkpoints, kept_store(SERVICE_ACCOUNT_ID), new_each_run=new_each_run)
        asked = []
        for n in range(3):
            if n:
                box_api.add_event("UPLOAD", item_event("f-alice"), created_by=by(ALICE, box_api))
            before = len(box_api.requests)

            connector = await runs.run()

            asked.append(len(asked_for_own_id(box_api, before)))
            assert connector._read_complete and checkpoints.cursor()["cursor"] == box_api.stream_head
        assert asked == [1, 1, 1]

    @EACH_RUN
    async def test_a_check_box_could_not_answer_leaves_only_its_own_run_unsettled(
        self, box_api, db, checkpoints, new_each_run
    ) -> None:
        """As above, and the check after the first refusal fails once: that run settles nothing, and the next one
        checks again and settles."""
        with_the_app_s_own_files(box_api, db)
        box_api.fail("GET", COLLABS_OF_ALICE, 403, times=10_000, as_user=ALICE)
        box_api.fail("GET", "/2.0/users/me", 503, times=1)
        runs = Runs(db, checkpoints, kept_store(SERVICE_ACCOUNT_ID), new_each_run=new_each_run)
        settled, asked = [], []
        for n in range(3):
            if n == 2:
                box_api.add_event("UPLOAD", item_event("f-alice"), created_by=by(ALICE, box_api))
            before = len(box_api.requests)

            connector = await runs.run()

            asked.append(len(asked_for_own_id(box_api, before)))
            settled.append(connector._read_complete and checkpoints.cursor() is not None)
        assert settled == [False, True, True]
        assert asked == [1, 1, 1]

    @EACH_RUN
    async def test_a_check_box_could_not_answer_holds_a_change_back_one_run(
        self, box_api, db, checkpoints, new_each_run
    ) -> None:
        with_the_app_s_own_files(box_api, db)
        runs = Runs(db, checkpoints, kept_store(SERVICE_ACCOUNT_ID), new_each_run=new_each_run)
        await runs.run()
        box_api.fail("GET", COLLABS_OF_ALICE, 403, times=10_000, as_user=ALICE)
        box_api.fail("GET", "/2.0/users/me", 503, times=1)
        held = []
        for _ in range(3):
            box_api.add_event("UPLOAD", item_event("f-alice"), created_by=by(ALICE, box_api))

            await runs.run()

            # The change's mark is kept for the next run instead of holding the stream.
            held.append(pending_marks(checkpoints, runs.store))
        assert held == [["item:f-alice"], [], []]
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    @EACH_RUN
    async def test_a_new_service_account_is_learned_and_its_upload_is_not_lost(
        self, box_api, db, checkpoints, new_each_run
    ) -> None:
        """The app is authorized again between two runs and signs in as a new service account, whose upload then
        arrives. Box refuses As-User with the new id, which the kept id did not foresee: that refusal must not count
        as Box's answer about anything. Box lists the new account, so the run links it and reads its drive before the
        events: that first refused call teaches the connector the new id, and the upload is then read as the app."""
        with_the_app_s_own_files(box_api, db)
        runs = Runs(db, checkpoints, kept_store(), new_each_run=new_each_run)
        await runs.run()
        box_api.service_account = "svc-2"
        box_api.add_user("svc-2", "svc2@boxdevedition.com", "PipesHub")
        db.active_emails.add("svc2@boxdevedition.com")
        box_api.add_file("f-new", "new.txt", "svc-2")
        box_api.add_event("UPLOAD", item_event("f-new", owner="svc-2"), created_by=by("svc-2", box_api))

        await runs.run()

        assert [r.path for r in box_api.requests if r.as_user == "svc-2"] == ["/2.0/folders/0"]
        assert runs.store.values[KEPT_ID_PATH] == {**THIS_APP, "userId": "svc-2"}
        assert "f-new" in db.records
        assert box_api.calls("GET", "/2.0/files/f-new")[-1].as_user is None
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

        await runs.run()

        assert [r.path for r in box_api.requests if r.as_user == "svc-2"] == ["/2.0/folders/0"]
        assert checkpoints.cursor()["cursor"] == box_api.stream_head


class TestContentEvents:
    async def test_an_upload_into_a_new_folder_also_stores_the_folder(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_folder("fold-new", "New", ALICE)
        box_api.add_file("file-1", "new.pdf", ALICE, parent="fold-new")
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))

        await connector.run_sync()

        assert db.records["file-1"].parent_external_record_id == "fold-new"
        assert "fold-new" in db.records

    async def test_a_moved_file_gets_its_new_parent(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "A", ALICE)
        box_api.add_folder("fold-b", "B", ALICE)
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-a")
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.items["file-1"]["parent"] = "fold-b"
        box_api.add_event("MOVE", item_event("file-1"), created_by=by(ALICE, box_api))

        await connector.run_sync()

        assert db.records["file-1"].parent_external_record_id == "fold-b"
        assert db.records["file-1"].path == "/All Files/B/plan.pdf"

    async def test_a_new_folder_event_syncs_the_folder_and_everything_in_it(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_folder("fold-new", "New", ALICE)
        box_api.add_folder("fold-sub", "Sub", ALICE, parent="fold-new")
        box_api.add_file("file-deep", "deep.txt", ALICE, parent="fold-sub")
        box_api.add_event("UPLOAD", item_event("fold-new", "folder"), created_by=by(ALICE, box_api))

        await connector.run_sync()

        assert {"fold-new", "fold-sub", "file-deep"} <= set(db.records)

    async def test_a_repeated_event_is_applied_once(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_file("file-1", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))
        box_api.events.append(dict(box_api.events[0]))

        await connector.run_sync()

        assert len(box_api.calls("GET", "/2.0/files/file-1")) == 1

    async def test_a_trashed_file_is_deleted(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        record_id = db.records["file-1"].id
        box_api.add_event("DELETE", item_event("file-1"), created_by=by(ALICE, box_api))

        await connector.run_sync()

        assert db.deleted_records == [record_id]
        assert "file-1" not in db.records

    async def test_a_deleted_folder_takes_its_contents_with_it(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Team", ALICE)
        box_api.add_folder("fold-b", "Sub", ALICE, parent="fold-a")
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-b")
        box_api.add_file("file-2", "keep.pdf", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_event("DELETE", item_event("fold-a", "folder"), created_by=by(ALICE, box_api))

        await connector.run_sync()

        assert not {"fold-a", "fold-b", "file-1"} & set(db.records)
        assert "file-2" in db.records

    async def test_a_folder_delete_the_graph_reports_as_failed_holds_the_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Team", ALICE)
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-a")
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_event("DELETE", item_event("fold-a", "folder"), created_by=by(ALICE, box_api))
        before = checkpoints.cursor()["cursor"]
        db.cascade_mode = "fail"

        await connector.run_sync()

        # The delete is kept as a mark, and while it narrows access unapplied the v1 position is withheld (a build
        # rolled back to walks); this build reads on from v2's.
        assert {"fold-a", "file-1"} <= set(db.records)
        assert pending_marks(checkpoints) == ["delete:fold-a"]
        assert checkpoints.cursor() is None and stream_position(checkpoints) == box_api.stream_head != before

        db.cascade_mode = None
        await connector.run_sync()

        assert not {"fold-a", "file-1"} & set(db.records)
        assert checkpoints.cursor()["cursor"] == box_api.stream_head and pending_marks(checkpoints) == []

    async def test_a_folder_delete_that_stopped_partway_is_finished_on_the_retry(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Team", ALICE)
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-a")
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_event("DELETE", item_event("fold-a", "folder"), created_by=by(ALICE, box_api))
        before = checkpoints.cursor()["cursor"]
        db.cascade_mode = "partial"

        await connector.run_sync()

        # The delete that stopped partway is kept as a mark and tried again in the same run.
        assert not {"fold-a", "file-1"} & set(db.records)
        assert checkpoints.cursor()["cursor"] == box_api.stream_head != before
        assert pending_marks(checkpoints) == []

    async def test_a_file_restored_from_trash_comes_back(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_event("DELETE", item_event("file-1"), created_by=by(ALICE, box_api))
        await connector.run_sync()
        assert "file-1" not in db.records
        box_api.add_event("UNDELETE", item_event("file-1"), created_by=by(ALICE, box_api))

        await connector.run_sync()

        assert "file-1" in db.records

    async def test_a_delete_that_could_not_be_saved_holds_the_cursor(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_event("DELETE", item_event("file-1"), created_by=by(ALICE, box_api))
        before = checkpoints.cursor()["cursor"]
        db.failing.add("on_record_deleted")

        await connector.run_sync()

        assert "file-1" in db.records
        assert pending_marks(checkpoints) == ["delete:file-1"]
        assert checkpoints.cursor() is None and stream_position(checkpoints) == box_api.stream_head != before

        db.failing.clear()
        await connector.run_sync()

        assert "file-1" not in db.records
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_delete_followed_by_a_restore_keeps_the_file(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        box_api.add_event("DELETE", item_event("file-1"), created_by=by(ALICE, box_api))
        box_api.add_event("UNDELETE", item_event("file-1"), created_by=by(ALICE, box_api))

        await connector.run_sync()

        assert db.deleted_records == []
        assert len(box_api.calls("GET", "/2.0/files/file-1")) == 1


class TestSharingEvents:
    async def test_an_invite_puts_the_file_in_the_collaborators_shared_with_me(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        collab_id = box_api.collaborate("file-1", BOB, role="editor")
        box_api.add_event(
            "COLLABORATION_INVITE", collab_event_source(box_api, "file-1", BOB, collab_id),
            created_by=by(ALICE, box_api), additional_details={"collab_id": collab_id},
        )

        await connector.run_sync()

        assert BOB_EMAIL in db.access("file-1")
        assert db.records["file-1"].shared_with_me_record_group_ids == [f"0S:{BOB_EMAIL}"]
        assert {r.as_user for r in box_api.calls("GET", "/2.0/files/file-1")} >= {BOB}

    async def test_a_removed_collaborator_loses_the_file(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        collab_id = box_api.collaborate("file-1", BOB)
        connector = await synced_connector(box_api, db, checkpoints)
        assert BOB_EMAIL in db.access("file-1")
        box_api.collaborations["file-1"].clear()
        box_api.add_event("COLLABORATION_REMOVE", collab_event_source(box_api, "file-1", BOB, collab_id))

        await connector.run_sync()

        assert BOB_EMAIL not in db.access("file-1")

    async def test_a_removed_folder_collaborator_loses_everything_inside(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Team", ALICE)
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-a")
        collab_id = box_api.collaborate("fold-a", BOB)
        connector = await synced_connector(box_api, db, checkpoints)
        bob_id = db.app_users[BOB_EMAIL].id
        assert {"fold-a", "file-1"} <= db.readable(BOB_EMAIL)
        source = collab_event_source(box_api, "fold-a", BOB, collab_id)
        box_api.collaborations["fold-a"].clear()
        box_api.add_event("COLLABORATION_REMOVE", source)

        await connector.run_sync()

        # Bob's own grant on the folder goes when the event is read; what is inside inherits from it, and the
        # folder's read confirms the removal. No grant is removed from what Box did not name.
        assert db.removed_principals == [("fold-a", "USER", bob_id)]
        assert not {"fold-a", "file-1"} & db.readable(BOB_EMAIL)

    async def test_without_a_licence_key_no_collaborator_is_read_or_removed(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Team", ALICE)
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-a")
        collab_id = box_api.collaborate("fold-a", BOB)
        connector = await synced_connector(box_api, db, checkpoints)
        db.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed from here on
        box_api.requests.clear()
        source = collab_event_source(box_api, "fold-a", BOB, collab_id)
        box_api.collaborations["fold-a"].clear()
        box_api.add_event("COLLABORATION_REMOVE", source)
        box_api.add_file("file-2", "notes.pdf", ALICE, parent="fold-a")
        box_api.add_event("UPLOAD", {
            **item_event("file-2"), "item_name": "notes.pdf", "parent": {"type": "folder", "id": "fold-a"},
            "owned_by": by(ALICE, box_api),
        }, created_by=by(ALICE, box_api))

        await connector.run_sync()

        # The content still syncs; no collaborator, group or member is read, and no stored access is removed.
        assert "file-2" in db.records
        assert db.removed_access == []
        assert db.removed_principals == []
        assert "fold-a" in db.readable(BOB_EMAIL)
        assert not [
            r.path for r in box_api.requests
            if "collaboration" in r.path or r.path.startswith(("/2.0/users/", "/2.0/groups"))
        ]

    async def test_a_collaborator_removed_while_unlicensed_loses_the_folder_once_licensed(
        self, box_api, db, checkpoints,
    ) -> None:
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Team", ALICE)
        collab_id = box_api.collaborate("fold-a", BOB)
        connector = await synced_connector(box_api, db, checkpoints)
        db.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed
        source = collab_event_source(box_api, "fold-a", BOB, collab_id)
        box_api.collaborations["fold-a"].clear()
        box_api.add_event("COLLABORATION_REMOVE", source)
        await connector.run_sync()
        assert "fold-a" in db.readable(BOB_EMAIL), "unlicensed, stored access stays"

        db.skips_permission_writes = AsyncMock(return_value=False)  # licensed again, no new event
        await connector.run_sync()

        # The removal was kept on its mark while unlicensed, so the licensed run applies it.
        assert "fold-a" not in db.readable(BOB_EMAIL)

    async def test_without_a_licence_key_a_rewritten_file_keeps_who_it_is_shared_with(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        box_api.collaborate("file-1", BOB)
        connector = await synced_connector(box_api, db, checkpoints)
        assert db.records["file-1"].shared_with, "licensed, the direct share is read"
        db.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed from here on
        box_api.requests.clear()
        box_api.add_event("UPLOAD", item_event("file-1"), created_by=by(ALICE, box_api))

        await connector.run_sync()

        # No collaborator is read, so who the file is shared with is unknown, not "nobody": None keeps the stored
        # SHARED_WITH people, where an empty list would remove them.
        assert db.records["file-1"].shared_with is None
        assert not [r.path for r in box_api.requests if "collaboration" in r.path]

    async def test_an_invite_revoked_in_the_same_batch_is_not_shared(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        source = {"type": "collaboration", "id": "collab-x", "item": {"type": "file", "id": "file-1"},
                  "accessible_by": {"type": "user", "id": BOB, "login": BOB_EMAIL}}
        details = {"collab_id": "collab-x"}
        box_api.add_event("COLLABORATION_INVITE", source, created_by=by(ALICE, box_api), additional_details=details)
        box_api.add_event("COLLABORATION_REMOVE", source, created_by=by(ALICE, box_api), additional_details=details)

        await connector.run_sync()

        assert not [r for r in box_api.calls("GET", "/2.0/files/file-1") if r.as_user == BOB]
        assert BOB_EMAIL not in db.access("file-1")

    async def test_a_replayed_share_of_a_folder_the_walk_read_is_not_read_again(self, box_api, db, checkpoints) -> None:
        """The full sync's replay drops marks for items its walk just wrote from a complete read: Bob sees
        Team at his root, so the walk links it to his "Shared with Me", and no read as Bob of what it holds is made."""
        enterprise(box_api, db)
        box_api.add_folder("fold-a", "Team", ALICE)
        box_api.add_file("file-1", "plan.pdf", ALICE, parent="fold-a")
        collab_id = box_api.collaborate("fold-a", BOB)
        box_api.add_event(
            "COLLABORATION_INVITE", collab_event_source(box_api, "fold-a", BOB, collab_id),
            created_by=by(ALICE, box_api), additional_details={"collab_id": collab_id},
        )
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert checkpoints.cursor() is not None
        assert not [r for r in box_api.requests if r.path.startswith("/2.0/folders/fold-a") and r.as_user == BOB]
        assert f"0S:{BOB_EMAIL}" in db.records["fold-a"].shared_with_me_record_group_ids
        assert BOB_EMAIL in db.access("fold-a") and "file-1" in db.readable(BOB_EMAIL)

    async def test_a_full_sync_replays_shares_made_before_the_connector_existed(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        collab_id = box_api.collaborate("file-1", BOB)
        box_api.add_event(
            "COLLABORATION_INVITE", collab_event_source(box_api, "file-1", BOB, collab_id),
            created_by=by(ALICE, box_api), additional_details={"collab_id": collab_id},
        )

        await synced_connector(box_api, db, checkpoints)

        history = [r for r in box_api.calls("GET", "/2.0/events") if r.query.get("stream_type") == "admin_logs"]
        assert history and history[0].query["stream_position"] == "0"
        assert db.records["file-1"].shared_with_me_record_group_ids == [f"0S:{BOB_EMAIL}"]


class TestOverlappingRuns:
    @staticmethod
    async def until_requested(requested: asyncio.Event) -> None:
        """The webhook's request reached the start path while the first sync is still held."""
        async with asyncio.timeout(10):
            await requested.wait()

    @staticmethod
    def start_path(monkeypatch: pytest.MonkeyPatch, connector: BoxConnector) -> tuple[list[SyncSpec], asyncio.Event]:
        """A webhook asks the sync start path for a run, which then runs ``run_sync`` (here at once, as run_sync_task would)."""
        requests: list[SyncSpec] = []
        requested = asyncio.Event()

        async def submit(spec: SyncSpec) -> SubmitResult:
            requests.append(spec)
            requested.set()
            await connector.run_sync()
            return SubmitResult.ACCEPTED

        monkeypatch.setattr(sync_dispatcher._Registry, "dispatcher", SimpleNamespace(submit=submit))
        return requests, requested

    async def test_a_webhook_during_a_sync_runs_one_follow_up_after_it(self, box_api, db, checkpoints, monkeypatch) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-1", "plan.pdf", ALICE)
        connector = await ready_connector(db, checkpoints)
        requests, requested = self.start_path(monkeypatch, connector)
        reached, release = box_api.hold("GET", "/2.0/users")
        full_sync = asyncio.create_task(connector.run_sync())
        try:
            assert await asyncio.get_running_loop().run_in_executor(None, reached.wait, 10)
            connector.handle_webhook_notification({"trigger": "FILE.UPLOADED"})
            await self.until_requested(requested)
        finally:
            release.set()
        await full_sync
        others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        await asyncio.gather(*others)

        assert [r.connector_id for r in requests] == [connector.connector_id]
        polls = [r.query["stream_position"] for r in box_api.calls("GET", "/2.0/events")
                 if r.query.get("stream_type") == "admin_logs_streaming" and r.query.get("limit") == "500"]
        assert polls == ["0"]
        assert len(box_api.calls("GET", "/2.0/users")) == 2

    async def test_a_webhook_after_an_incomplete_full_sync_resumes_the_history(self, box_api, db, checkpoints, monkeypatch) -> None:
        enterprise(box_api, db)
        box_api.page_cap["/2.0/events"] = 1
        for _ in range(200):
            box_api.add_event("COLLABORATION_INVITE", {})
        box_api.add_file("file-1", "plan.pdf", ALICE)
        collab_id = box_api.collaborate("file-1", BOB)
        box_api.add_event(
            "COLLABORATION_INVITE", collab_event_source(box_api, "file-1", BOB, collab_id),
            created_by=by(ALICE, box_api), additional_details={"collab_id": collab_id},
        )
        connector = await ready_connector(db, checkpoints)
        requests, requested = self.start_path(monkeypatch, connector)
        reached, release = box_api.hold("GET", "/2.0/events", {"stream_type": "admin_logs", "stream_position": "5"})
        full_sync = asyncio.create_task(connector.run_sync())
        try:
            assert await asyncio.get_running_loop().run_in_executor(None, reached.wait, 10)
            connector.handle_webhook_notification({"trigger": "FILE.UPLOADED"})
            await self.until_requested(requested)
        finally:
            release.set()
        await full_sync
        await asyncio.gather(*[t for t in asyncio.all_tasks() if t is not asyncio.current_task()])

        history = [r.query["stream_position"] for r in box_api.calls("GET", "/2.0/events") if r.query.get("stream_type") == "admin_logs"]
        assert history[200] == "200"
        assert db.records["file-1"].shared_with_me_record_group_ids == [f"0S:{BOB_EMAIL}"]
        assert len(box_api.calls("GET", "/2.0/users")) == 2

    async def test_a_webhook_after_an_incomplete_full_sync_leaves_a_stale_cursor_stale(self, box_api, db, checkpoints, monkeypatch) -> None:
        enterprise(box_api, db)
        box_api.add_file("file-a", "a.txt", ALICE)
        connector = await synced_connector(box_api, db, checkpoints)
        requests, requested = self.start_path(monkeypatch, connector)
        old = int((datetime.now(timezone.utc) - timedelta(days=15)).timestamp() * 1000)
        checkpoints.cursor()["cursor_updated_at"] = old
        box_api.fail("GET", "/2.0/folders/0/items", 503, times=1000, as_user=ALICE)
        users_before = len(box_api.calls("GET", "/2.0/users"))
        reached, release = box_api.hold("GET", "/2.0/users")
        full_sync = asyncio.create_task(connector.run_sync())
        try:
            assert await asyncio.get_running_loop().run_in_executor(None, reached.wait, 10)
            connector.handle_webhook_notification({"trigger": "FILE.UPLOADED"})
            await self.until_requested(requested)
        finally:
            release.set()
        await full_sync
        await asyncio.gather(*[t for t in asyncio.all_tasks() if t is not asyncio.current_task()])

        # The held full sync and the webhook's follow-up both ran a full sync, and neither moved the stale cursor on:
        # while a walk is owed there is none, so a build that walks when it finds none walks too.
        assert len(box_api.calls("GET", "/2.0/users")) - users_before == 2
        assert checkpoints.cursor() is None
        owed = next(v for k, v in checkpoints.sync_points.items() if k.endswith("/records/event_stream_cursor_v2"))
        assert owed["reasons"] == ["walk-incomplete"]
