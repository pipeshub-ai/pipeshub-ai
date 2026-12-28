"""What a Box run's owner is told, and how the run ends, when Box refuses or fails a read the run needs.

Each test sends notices through the real path (``notify`` -> ``_prepare_notification`` -> the platform's repeat cache)
with only the broker faked, so a count is what an admin would receive. The repeat cache is process wide: each test starts
it empty, and clears it again to stand for a restart.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    ROOT_ID,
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
from test_box_walk_once_behaviour import (
    WALK_KEY,
    calls_allowed,
    listed_folders,
    three_users,
)

from app.config.constants.arangodb import AppStatus
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    IncompleteSyncError,
)
from app.connectors.core.base.connector.failure_notices import (
    ReconnectRequiredError,
    SyncIncompleteError,
)
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.box import connector as box_connector
from app.connectors.sources.box import events as box_events
from app.connectors.sources.box.connector import (
    INCOMPLETE_RUNS_BEFORE_NOTICE,
    BoxConnector,
)
from app.connectors.sources.box.events import Mark
from app.connectors.sources.box.governor import SERVER_BACKOFF
from app.services.notification.types import NotificationType
from app.sources.client.box.box import SignInRefused
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.log_capture import assert_not_logged

if TYPE_CHECKING:
    from collections.abc import Callable, Container

ALICE, BOB, CAROL = "u-alice", "u-bob", "u-carol"
ALICE_EMAIL, BOB_EMAIL = "alice@acme.test", "bob@acme.test"
SERVER_TRIES = len(SERVER_BACKOFF) + 1
INCOMPLETE_PATH = f"/services/connectors/{CONNECTOR_ID}/box_incomplete_runs"
REFUSED = "access_denied_insufficient_permissions"
PROBLEMS = "sync finished with problems"


@pytest.fixture(autouse=True)
def cache(monkeypatch: pytest.MonkeyPatch) -> dict:
    c: dict = {}
    monkeypatch.setattr(BaseConnector, "_notification_cache", c)
    return c


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner's set of connectors it repeats a full sync for lives as long as the process."""
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


def with_broker(connector: BoxConnector) -> AsyncMock:
    publish = AsyncMock(return_value=True)
    connector._notification_service = SimpleNamespace(publish_notification=publish)
    return publish


async def delivered(connector: BoxConnector) -> None:
    await asyncio.gather(*list(connector._background_tasks))


def sent(publish: AsyncMock) -> list[dict]:
    return [c.kwargs for c in publish.await_args_list]


def titled(publish: AsyncMock, words: str) -> list[dict]:
    return [n for n in sent(publish) if words in n["title"]]


def alice(box_api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    box_api.add_user(ALICE, ALICE_EMAIL, "Alice Example")
    db.active_emails.add(ALICE_EMAIL)
    box_api.add_file("file-1", "plan.pdf", ALICE)


async def platform_full_sync(connector: BoxConnector, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb) -> None:
    """A full sync as the platform runs one: its prep deletes every sync point, then the runner unlinks what it did not
    see. The fake processor notes what it writes, as the real one does."""
    checkpoints.sync_points.clear()
    await run_sync_task(connector, CONNECTOR_ID, runner_graph(db), logging.getLogger("test.box.runner"),
                        start_status=AppStatus.FULL_SYNCING.value)


def finance(box_api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """Alice owns budget.xlsx; Bob reads it only as a member of the Finance group."""
    alice(box_api, db)
    box_api.add_user(BOB, BOB_EMAIL, "Bob Example")
    db.active_emails.add(BOB_EMAIL)
    box_api.add_group("g-1", "Finance", (ALICE, BOB))
    box_api.add_file("budget", "budget.xlsx", ALICE)
    box_api.collaborate("budget", "g-1", kind="group")


async def told_connector(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
                         **kw: object) -> tuple[BoxConnector, AsyncMock]:
    connector = await ready_connector(db, checkpoints, **kw)
    return connector, with_broker(connector)


class TestARefusedSignInFailsTheRun:
    """Box refuses the app's sign-in: the run ends failed, not succeeded, and its owner gets one reconnect notice."""

    @pytest.mark.parametrize("path", ["full", "incremental"])
    async def test_the_run_fails_with_one_reconnect_notice(self, box_api, db, checkpoints, path) -> None:
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        if path == "incremental":
            await connector.run_sync()
            assert checkpoints.cursor() is not None
        box_api.refuse_tokens = True
        box_api.valid_tokens.clear()

        await run_refused(connector)
        await delivered(connector)

        notices = sent(publish)
        assert [n["type"] for n in notices] == [NotificationType.CONNECTOR_AUTH_ERROR]
        assert notices[0]["title"].endswith("needs to be reconnected") and "@" not in notices[0]["message"]

    async def test_each_connector_gets_its_own_reconnect_notice(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        first, p1 = await told_connector(box_api, db, checkpoints)
        second = BoxConnector(logging.getLogger("test.box"), db, checkpoints,
                              FakeConfigService("box-2", ccg_config(), checkpoints.kv), "box-2", "team", "creator-1")
        assert await second.init() is True
        p2 = with_broker(second)
        box_api.refuse_tokens = True
        for c in (first, second, first, second):
            await run_refused(c)
            await delivered(c)

        # One each: the second run's notice is the same, inside the platform's repeat window.
        assert len(sent(p1)) == 1 and len(sent(p2)) == 1


class TestARefusedScope:
    """A 403 on a whole list the run needs means the app lacks a scope or is not authorized: the owner is told which
    scope to turn on, in plain words, and a run that could not do its job ends failed."""

    async def test_a_refused_user_list_fails_the_run_and_names_the_scope(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/users", 403, times=100, code=REFUSED)

        with pytest.raises(SyncIncompleteError) as raised:
            await connector.run_sync()
        await delivered(connector)

        # Also the platform's "ran to the end, not everything read": nothing it did not see is unlinked.
        assert isinstance(raised.value, IncompleteSyncError)
        [notice] = titled(publish, PROBLEMS)
        assert "'Manage users' scope" in notice["message"] and f"HTTP 403, Box code {REFUSED}" in notice["message"]
        assert checkpoints.cursor() is None and "file-1" not in db.records

    async def test_a_refused_event_stream_is_never_walked_but_a_manual_full_sync_walks(
        self, box_api, db, checkpoints,
    ) -> None:
        """Without the events scope no walk can settle, and a walk costs a call for every item in Box: scheduled runs
        fail and walk nothing, the owner gets one notice for the repeat window, and only a manual Full sync walks."""
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/events", 403, times=1000, code=REFUSED, query={"stream_type": "admin_logs_streaming"})

        for _ in range(3):
            told = await run_failed(connector)
            await delivered(connector)
            assert "'Manage enterprise properties' scope" in told

        assert box_api.calls("GET", "/2.0/folders/0/items") == [] and "file-1" not in db.records
        [notice] = titled(publish, PROBLEMS)
        assert "not applied until that permission is restored" in notice["message"]
        assert "manual Full sync reads all of Box again" in notice["message"]

        with pytest.raises(IncompleteSyncError):
            await platform_full_sync(connector, checkpoints, db)
        assert "file-1" in db.records and len(box_api.calls("GET", "/2.0/folders/0/items")) == 1

    async def test_a_refused_event_poll_fails_an_incremental_run(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        cursor = dict(checkpoints.cursor())
        box_api.fail("GET", "/2.0/events", 403, times=10, code=REFUSED)

        told = await run_failed(connector)

        assert "'Manage enterprise properties' scope" in told
        assert checkpoints.cursor() == cursor

    async def test_a_refused_group_list_is_told_once_a_window_and_the_run_succeeds(self, box_api, db, checkpoints) -> None:
        """The rest of the run synced and stored group members stay: told, not failed. The platform's repeat window keeps
        it to one notice; a restart (its cache empty) tells it again."""
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/groups", 403, times=100, code=REFUSED)

        for _ in range(2):
            await connector.run_sync()
            await delivered(connector)
        assert len(titled(publish, PROBLEMS)) == 1

        BaseConnector._notification_cache.clear()
        await connector.run_sync()
        await delivered(connector)

        notices = titled(publish, PROBLEMS)
        assert len(notices) == 2
        assert "'Manage groups' scope" in notices[-1]["message"] and "@" not in notices[-1]["message"]
        assert "file-1" in db.records


class TestWhatARefusalKeeps:
    """A list Box refuses is told, not failed, only because nothing stored is taken for it: a platform full sync, whose
    unlink takes every node the run did not see, keeps what the refused list would have named."""

    async def test_a_refused_group_list_on_a_full_sync_keeps_the_stored_groups(self, box_api, db, checkpoints) -> None:
        finance(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert "budget" in db.readable(BOB_EMAIL)
        box_api.fail("GET", "/2.0/groups", 403, times=100, code=REFUSED)

        await platform_full_sync(connector, checkpoints, db)
        await delivered(connector)

        assert db.group_members["g-1"] == sorted([ALICE_EMAIL, BOB_EMAIL])
        assert "budget" in db.readable(BOB_EMAIL)
        [notice] = titled(publish, PROBLEMS)
        assert "'Manage groups' scope" in notice["message"]

    async def test_a_refused_member_list_on_a_full_sync_keeps_that_group(self, box_api, db, checkpoints) -> None:
        finance(box_api, db)
        box_api.add_group("g-2", "Legal", (ALICE,))
        connector, _ = await told_connector(box_api, db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        box_api.fail("GET", "/2.0/groups/g-1/memberships", 403, times=100, code=REFUSED)
        box_api.memberships["g-2"] = [ALICE, BOB]

        await platform_full_sync(connector, checkpoints, db)

        assert "budget" in db.readable(BOB_EMAIL) and db.group_members["g-1"] == sorted([ALICE_EMAIL, BOB_EMAIL])
        # The other groups are still read and written.
        assert db.group_members["g-2"] == sorted([ALICE_EMAIL, BOB_EMAIL])

    @pytest.mark.parametrize("refused", ["/2.0/groups", "/2.0/groups/g-1/memberships"], ids=["the group list", "its members"])
    async def test_a_refused_group_has_no_members_once_the_licence_limit_is_lifted(self, box_api, db, checkpoints, refused) -> None:
        """Bob left the group while the connector was limited, when no access was read. The full sync after which the limit
        goes does not let him in again by the members stored before."""
        finance(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert "budget" in db.readable(BOB_EMAIL)
        db.access_limit = "CREATOR"
        box_api.memberships["g-1"] = [ALICE]
        box_api.fail("GET", refused, 403, times=100, code=REFUSED)

        await platform_full_sync(connector, checkpoints, db)
        await delivered(connector)

        assert db.group_members["g-1"] == [] and "budget" not in db.readable(BOB_EMAIL)
        assert connector.full_sync_coverage().complete, "so the limit goes"
        [notice] = titled(publish, PROBLEMS)
        assert "nobody gets access in PipesHub through a Box group until it does" in notice["message"]

        db.access_limit = None
        await platform_full_sync(connector, checkpoints, db)
        assert db.group_members["g-1"] == []

        box_api.faults.clear()
        await connector.run_sync()
        assert db.group_members["g-1"] == [ALICE_EMAIL]

    async def test_a_group_shown_before_the_list_is_refused_keeps_the_members_just_read(self, box_api, db, checkpoints) -> None:
        """Box shows the first thousand groups, and refuses the rest of the list."""
        finance(box_api, db)
        for n in range(1000):
            box_api.add_group(f"g-{n + 2}", f"Team {n}", ())
        box_api.memberships["g-1001"] = [BOB]
        connector, _ = await told_connector(box_api, db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert db.group_members["g-1001"] == [BOB_EMAIL]
        db.access_limit = "CREATOR"
        box_api.fail("GET", "/2.0/groups", 403, times=100, code=REFUSED, query={"offset": "1000"})

        await platform_full_sync(connector, checkpoints, db)

        assert db.group_members["g-1"] == sorted([ALICE_EMAIL, BOB_EMAIL]) and db.group_members["g-1001"] == []

    async def test_a_refused_share_history_on_a_full_sync_keeps_what_only_it_found(self, box_api, db, checkpoints) -> None:
        """Carol, who is not a PipesHub user, shares plan.pdf with Bob as access only: no root lists it, so only the
        sharing history finds it. Refused later, the history finds nothing, and the sweep of what the walk did not reach
        reads the stored record again as its owner, so it stays."""
        alice(box_api, db)
        box_api.add_user(BOB, BOB_EMAIL, "Bob Example")
        box_api.add_user(CAROL, "carol@acme.test", "Carol Example")
        db.active_emails.add(BOB_EMAIL)
        box_api.add_file("plan", "plan.pdf", CAROL)
        collab_id = box_api.collaborate("plan", BOB, access_only=True)
        box_api.add_event(
            "COLLABORATION_INVITE",
            {"type": "collaboration", "id": collab_id, "item": {"type": "file", "id": "plan"},
             "accessible_by": {"type": "user", "id": BOB, "login": BOB_EMAIL}},
            created_by={"type": "user", "id": CAROL, "login": "carol@acme.test"},
            additional_details={"collab_id": collab_id},
        )
        connector, _ = await told_connector(box_api, db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert "plan" in db.readable(BOB_EMAIL)
        assert not [r for r in box_api.calls("GET", "/2.0/folders/0/items") if r.as_user == CAROL]
        box_api.fail("GET", "/2.0/events", 403, times=100, code=REFUSED, query={"stream_type": "admin_logs"})
        before = len(box_api.requests)

        await platform_full_sync(connector, checkpoints, db)

        assert [r for r in box_api.requests[before:] if r.query.get("stream_type") == "admin_logs"], "the 403 was met"
        assert "plan" in db.readable(BOB_EMAIL) and "plan" not in db.unlinked


class TestAFailedEventPoll:
    """The event stream answers with an error: the changes since the last sync were not read, so the run is not a
    success. The stream position stays, so nothing is skipped once Box answers again."""

    @pytest.mark.parametrize(("status", "code"), [(503, "unavailable"), (400, "invalid_parameter")])
    async def test_a_failed_poll_is_told_and_keeps_the_position(self, box_api, db, checkpoints, status, code) -> None:
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        cursor = dict(checkpoints.cursor())
        box_api.fail("GET", "/2.0/events", status, times=SERVER_TRIES * 3, code=code)

        told = await run_incomplete(connector)
        await delivered(connector)

        assert f"HTTP {status}, Box code {code}" in told and "event stream could not be read" in told
        assert checkpoints.cursor() == cursor
        assert len(titled(publish, PROBLEMS)) == 1

        box_api.faults.clear()
        await connector.run_sync()
        assert checkpoints.cursor()["cursor"] == box_api.stream_head


POLL_REFUSALS_PATH = f"/services/connectors/{CONNECTOR_ID}/box_poll_refusals"


class TestWhoReportsAnIncrementalRun:
    """``run_sync`` calls the incremental run and reports its outcome; called on its own, that run reports it itself."""

    async def test_inside_a_sync_a_refused_sign_in_is_told_once(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, _ = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        connector.notify = AsyncMock()  # counted as sent, before the platform drops repeats
        box_api.refuse_app_from("GET", "/2.0/events")

        await run_refused(connector)

        assert [c.kwargs["type"] for c in connector.notify.await_args_list] == [NotificationType.CONNECTOR_AUTH_ERROR]

    async def test_inside_a_sync_an_incomplete_run_is_counted_once(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, _ = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        db.fail_group_write_for.add("PUBLIC")  # the incremental run ends incomplete, not failed

        await connector.run_sync()

        assert checkpoints.kv[INCOMPLETE_PATH] == {"runs": 1, "told": False}

    async def test_called_while_a_sync_runs_it_reports_its_own_outcome(self, box_api, db, checkpoints) -> None:
        """It waits for the sync that runs, and is a run of its own from then on: its failed poll is told, too."""
        alice(box_api, db)
        connector, _ = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        connector.notify = AsyncMock()
        box_api.fail("GET", "/2.0/events", 503, times=SERVER_TRIES * 2)

        began, run = asyncio.Event(), connector._run_sync

        async def announced() -> None:
            began.set()
            await run()

        connector._run_sync = announced
        running = asyncio.create_task(connector.run_sync())
        await began.wait()
        ended = await asyncio.gather(running, connector.run_incremental_sync(), return_exceptions=True)

        assert ended == [None, None]
        titles = [c.kwargs["title"] for c in connector.notify.await_args_list]
        assert [t.endswith(PROBLEMS) for t in titles] == [True, True]


class TestARefusedPoll:
    """A 403 on the poll is a refused scope: no run walks for it, whatever their number, and the position is kept for
    when the scope is back. A 4xx that does not name the position may be a lost position: the second in a row walks
    once, and the streak walks no more."""

    async def test_a_refused_poll_never_walks_and_costs_one_poll_a_run(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        cursor = dict(checkpoints.cursor())
        box_api.fail("GET", "/2.0/events", 403, times=1000, code=REFUSED)
        walks = len(box_api.calls("GET", "/2.0/folders/0/items"))

        for _ in range(10):
            polls = len(box_api.calls("GET", "/2.0/events"))
            told = await run_failed(connector)
            assert len(box_api.calls("GET", "/2.0/events")) - polls == 1
        await delivered(connector)

        assert len(box_api.calls("GET", "/2.0/folders/0/items")) == walks, "a refused scope walks nothing"
        assert "not applied until that permission is restored" in told and "manual Full sync" in told
        assert len(titled(publish, PROBLEMS)) == 1 and checkpoints.cursor() == cursor

        box_api.faults.clear()
        await connector.run_sync()
        assert checkpoints.cursor()["cursor"] == box_api.stream_head
        assert len(box_api.calls("GET", "/2.0/folders/0/items")) == walks, "the scope back: events go on, no walk"

    async def test_a_streak_walks_once_and_a_refusal_after_it_walks_no_more(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, _ = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        walks = len(box_api.calls("GET", "/2.0/folders/0/items"))
        box_api.fail("GET", "/2.0/events", 400, times=2, code="invalid_parameter")
        await run_incomplete(connector)
        await connector.run_sync()  # the second refusal: one walk, from a new anchor
        assert len(box_api.calls("GET", "/2.0/folders/0/items")) == walks + 1

        box_api.fail("GET", "/2.0/events", 400, times=3, code="invalid_parameter")
        for _ in range(3):
            await run_incomplete(connector)

        assert len(box_api.calls("GET", "/2.0/folders/0/items")) == walks + 1, "the same streak walks once"

    async def test_a_new_anchor_refused_too_is_not_walked(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, _ = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        walks = len(box_api.calls("GET", "/2.0/folders/0/items"))
        box_api.fail("GET", "/2.0/events", 400, times=1000, code="invalid_parameter")

        for _ in range(5):
            await run_incomplete(connector)

        assert len(box_api.calls("GET", "/2.0/folders/0/items")) == walks

    async def test_a_position_refused_twice_is_walked_past_and_taken_again(self, box_api, db, checkpoints) -> None:
        """A 400 that does not name the position: once may pass, twice in a row is taken as a lost position."""
        alice(box_api, db)
        connector, _ = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        box_api.add_file("file-2", "notes.txt", ALICE)  # no event: only a walk finds it
        box_api.fail("GET", "/2.0/events", 400, times=2, code="invalid_parameter")

        await run_incomplete(connector)
        assert "file-2" not in db.records

        await connector.run_sync()
        assert "file-2" in db.records and checkpoints.cursor()["cursor"] == box_api.stream_head

        await connector.run_sync()
        assert POLL_REFUSALS_PATH not in checkpoints.kv

    async def test_an_answered_poll_starts_the_count_again(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, _ = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        walks = len(box_api.calls("GET", "/2.0/folders/0/items"))
        for _ in range(2):
            box_api.fail("GET", "/2.0/events", 400, times=1, code="invalid_parameter")
            await run_incomplete(connector)
            await connector.run_sync()

        assert len(box_api.calls("GET", "/2.0/folders/0/items")) == walks
        assert POLL_REFUSALS_PATH not in checkpoints.kv

    async def test_the_count_survives_a_restart(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        shared = FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        connector, _ = await told_connector(box_api, db, checkpoints, config_service=shared)
        await connector.run_sync()
        walks = len(box_api.calls("GET", "/2.0/folders/0/items"))
        box_api.fail("GET", "/2.0/events", 400, times=2, code="invalid_parameter")
        await run_incomplete(connector)

        restarted, _ = await told_connector(box_api, db, checkpoints, config_service=shared)
        await restarted.run_sync()

        assert len(box_api.calls("GET", "/2.0/folders/0/items")) == walks + 1


class TestAStartThatFails:
    """init() fails where nobody sees it (a scheduled start): the owner is told why, without Box's text or the secret."""

    async def test_a_start_that_fails_says_why_without_the_secret(self, db, checkpoints, monkeypatch, caplog) -> None:
        said = " ".join(["bad client secret", "csecret", "for", ALICE_EMAIL])  # not in this line, which a stack shows

        async def refuse(_config: object) -> object:
            raise RuntimeError(said)

        monkeypatch.setattr(box_connector.BoxClient, "build_with_config", refuse)
        connector = BoxConnector(logging.getLogger("test.box"), db, checkpoints,
                                 FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv), CONNECTOR_ID, "team",
                                 "creator-1")
        publish = with_broker(connector)
        with caplog.at_level(logging.DEBUG, logger="test.box"):
            assert await connector.init() is False
            await connector.on_background_init_failed(None)
            await delivered(connector)

        [notice] = sent(publish)
        assert notice["title"].endswith("could not start") and "RuntimeError" in notice["message"]
        assert "csecret" not in notice["message"] and ALICE_EMAIL not in notice["message"]
        assert_not_logged(caplog.records, "csecret", ALICE_EMAIL)

    async def test_a_refused_sign_in_at_start_asks_to_reconnect(self, db, checkpoints, monkeypatch) -> None:
        async def refuse(_config: object) -> object:
            raise SignInRefused()

        monkeypatch.setattr(box_connector.BoxClient, "build_with_config", refuse)
        connector = BoxConnector(logging.getLogger("test.box"), db, checkpoints,
                                 FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv), CONNECTOR_ID, "team",
                                 "creator-1")
        publish = with_broker(connector)
        assert await connector.init() is False
        await connector.on_background_init_failed(None)
        await delivered(connector)

        assert [n["type"] for n in sent(publish)] == [NotificationType.CONNECTOR_AUTH_ERROR]

    async def test_the_reason_is_the_last_starts(self, db, checkpoints, monkeypatch) -> None:
        """A start that failed for one reason, then one that raised before it could say why: the notice gives what
        the second raised, not the first's stale reason."""
        config = FakeConfigService(CONNECTOR_ID, {"auth": {"clientId": "cid"}}, checkpoints.kv)
        connector = BoxConnector(logging.getLogger("test.box"), db, checkpoints, config, CONNECTOR_ID, "team", "creator-1")
        publish = with_broker(connector)
        assert await connector.init() is False

        async def unreadable(*_a: object, **_k: object) -> object:
            raise TimeoutError()

        monkeypatch.setattr(config, "get_config", unreadable)
        with pytest.raises(TimeoutError) as raised:
            await connector.init()
        await connector.on_background_init_failed(raised.value)
        await delivered(connector)

        [notice] = sent(publish)
        assert "TimeoutError" in notice["message"] and "sign-in settings" not in notice["message"]

    @pytest.mark.parametrize(("config", "reason"), [
        ({}, "its configuration is missing"),
        ({"sync": {"selectedStrategy": "SCHEDULED"}}, "its sign-in settings are missing"),
        ({"auth": {"clientId": "cid", "clientSecret": "csecret"}}, "its sign-in settings are incomplete"),
    ])
    async def test_a_start_without_its_settings_says_what_is_missing(self, db, checkpoints, config, reason) -> None:
        connector = BoxConnector(logging.getLogger("test.box"), db, checkpoints,
                                 FakeConfigService(CONNECTOR_ID, config, checkpoints.kv), CONNECTOR_ID, "team",
                                 "creator-1")
        publish = with_broker(connector)
        assert await connector.init() is False
        await connector.on_background_init_failed(None)
        await delivered(connector)

        [notice] = sent(publish)
        assert f"({reason})" in notice["message"]


class TestABackoffEndsWithItsCause:
    """The platform holds back a notice it sent recently, for a window that doubles each time it is held. Once a run or
    a start goes through, the cause cleared: if it comes back, the owner is told at once."""

    async def test_a_cause_back_after_a_good_run_is_told_at_once(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/users", 403, times=1, code=REFUSED)
        await run_failed(connector)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/users", 403, times=1, code=REFUSED)
        await run_failed(connector)
        await delivered(connector)

        assert len(titled(publish, PROBLEMS)) == 2

    async def test_a_cause_that_stays_is_still_told_once_a_window(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/groups", 403, times=100, code=REFUSED)
        for _ in range(3):
            await connector.run_sync()  # told, not failed: not a run whose cause cleared
        await delivered(connector)

        assert len(titled(publish, PROBLEMS)) == 1

    async def test_a_start_that_fails_again_after_a_good_start_is_told_at_once(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        built = box_connector.BoxClient.build_with_config

        async def refuse(_config: object) -> object:
            raise RuntimeError("unavailable")

        connector = BoxConnector(logging.getLogger("test.box"), db, checkpoints,
                                 FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv), CONNECTOR_ID, "team",
                                 "creator-1")
        publish = with_broker(connector)
        for build in (refuse, built, refuse):
            monkeypatch.setattr(box_connector.BoxClient, "build_with_config", build)
            if not await connector.init():
                await connector.on_background_init_failed(None)
        await delivered(connector)

        assert len([n for n in sent(publish) if n["title"].endswith("could not start")]) == 2


async def test_the_log_does_not_name_the_box_account(box_api, db, checkpoints, caplog) -> None:
    config = {"auth": {"clientId": "cid", "clientSecret": "csecret", "enterpriseId": "ent-77310"}}
    connector = BoxConnector(logging.getLogger("test.box"), db, checkpoints,
                             FakeConfigService(CONNECTOR_ID, config, checkpoints.kv), CONNECTOR_ID, "team", "creator-1")
    with caplog.at_level(logging.DEBUG):
        assert await connector.init() is True

    assert "box.init.done" in caplog.text
    assert_not_logged(caplog.records, "77310")


class TestRepeatedPartialReads:
    """Runs that end without reading all of Box, with no notice of their own, are counted: the owner is told once after
    a few in a row, a restart neither repeats nor loses that, and a run that reads everything starts the count again."""

    async def test_told_once_survives_a_restart_and_rearms_after_a_good_run(
        self, box_api, db, checkpoints, governor_clock,
    ) -> None:
        alice(box_api, db)
        shared = FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        connector, publish = await told_connector(box_api, db, checkpoints, config_service=shared)
        box_api.fail("GET", "/2.0/folders/0/items", 503, times=SERVER_TRIES * 100, as_user=ALICE)
        await run_incomplete(connector)  # the first full sync says so itself: not counted
        for run in range(1, INCOMPLETE_RUNS_BEFORE_NOTICE + 1):
            await connector.run_sync()  # read in part, but not failed: the walk is owed again
            await delivered(connector)
            assert len(titled(publish, "keeps ending")) == (1 if run == INCOMPLETE_RUNS_BEFORE_NOTICE else 0), run

        BaseConnector._notification_cache.clear()  # a restart: a new connector, an empty repeat cache, the same KV
        connector, publish = await told_connector(box_api, db, checkpoints, config_service=shared)
        await connector.run_sync()
        await delivered(connector)
        assert titled(publish, "keeps ending") == []

        box_api.faults.clear()
        governor_clock.now += 3600  # past the breaker's cool-down the 503s opened
        await connector.run_sync()
        assert checkpoints.kv[INCOMPLETE_PATH] == {"runs": 0, "told": False}

        box_api.fail("GET", "/2.0/folders/0/items", 503, times=SERVER_TRIES * 100, as_user=ALICE)
        checkpoints.sync_points.clear()  # the good run saved a cursor: walk again so the fault is met
        await run_incomplete(connector)
        for _ in range(INCOMPLETE_RUNS_BEFORE_NOTICE):
            await connector.run_sync()
            await delivered(connector)
        assert len(titled(publish, "keeps ending")) == 1, checkpoints.kv.get(INCOMPLETE_PATH)

    async def test_a_complete_run_writes_no_count(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert INCOMPLETE_PATH not in checkpoints.kv

    async def test_a_store_that_fails_never_fails_the_run(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        box_api.fail("GET", "/2.0/folders/0/items", 503, times=SERVER_TRIES * 100, as_user=ALICE)

        async def refuse(*_a: object, **_k: object) -> bool:
            raise RuntimeError("store down")

        await run_incomplete(connector)  # the first full sync says so itself; the walk after it is counted
        connector.config_service.update_config = refuse
        await connector.run_sync()  # must not raise


class TestAFullSyncThatLostSomething:
    """The first sync, or a full sync the platform runs, that Box did not let read everything ends partial at once and
    says what is missing. What it read is kept, nothing unread is unlinked, and the runs after it read only what is left
    and keep to the rule of three in a row (``TestRepeatedPartialReads``)."""

    @staticmethod
    def two_folders(box_api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
        """alice's Plans holds Old, with old.txt in it, and new.txt; Notes holds a.txt; gone.txt is at the top."""
        alice(box_api, db)
        box_api.add_folder("1001", "Plans", ALICE)
        box_api.add_folder("1003", "Old", ALICE, parent="1001")
        box_api.add_file("2001", "old.txt", ALICE, parent="1003")
        box_api.add_file("2002", "new.txt", ALICE, parent="1001")
        box_api.add_folder("1002", "Notes", ALICE)
        box_api.add_file("2003", "a.txt", ALICE, parent="1002")
        box_api.add_file("gone", "gone.txt", ALICE)

    @staticmethod
    async def full_sync(connector: BoxConnector, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb, kind: str) -> str:
        """The run's notice text: it must end partial."""
        if kind == "the first":
            return await run_incomplete(connector)
        return await run_incomplete(connector, lambda: platform_full_sync(connector, checkpoints, db))

    @pytest.mark.parametrize("kind", ["the first", "the platform's"])
    @pytest.mark.parametrize("fault", ["503", "a dropped connection"])
    async def test_a_folder_it_could_not_list_is_named_and_the_next_run_reads_only_what_is_left(
        self, box_api, db, checkpoints, governor_clock, kind, fault,
    ) -> None:
        self.two_folders(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        if kind != "the first":
            await connector.run_sync()
            box_api.items.pop("gone")
            box_api.add_file("2004", "later.txt", ALICE, parent="1003")
        if fault == "503":
            box_api.fail("GET", "/2.0/folders/1003/items", 503, times=1000)
        else:
            box_api.drop("/2.0/folders/1003/items", 1000)

        text = await self.full_sync(connector, checkpoints, db, kind)
        await delivered(connector)

        assert "Box folder 1001" in text and "The next sync tries again" in text
        assert ("HTTP 503" if fault == "503" else "no answer") in text
        assert len(titled(publish, PROBLEMS)) == 1 and titled(publish, "keeps ending") == []
        readable = db.readable(ALICE_EMAIL)
        assert {"1002", "2003", "2002", "file-1"} <= readable
        # Nothing it did not see is taken away: not old.txt, and not gone.txt either, though that one left Box.
        assert readable & {"2001", "gone"} == ({"gone"} if kind == "the first" else {"2001", "gone"})
        box_api.faults.clear()
        box_api._drops.clear()
        governor_clock.now += 3600
        before = len(box_api.requests)
        await connector.run_sync()
        assert {"1003", "2001"} | ({"2004"} if kind != "the first" else set()) <= db.readable(ALICE_EMAIL)
        listed = {r.path for r in box_api.requests[before:] if r.path.endswith("/items")}
        assert listed == {"/2.0/folders/0/items", "/2.0/folders/1001/items", "/2.0/folders/1003/items"}

    @pytest.mark.parametrize("kind", ["the first", "the platform's"])
    async def test_an_account_whose_files_it_could_not_list_is_named_by_its_box_id(
        self, box_api, db, checkpoints, kind,
    ) -> None:
        finance(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        if kind != "the first":
            await connector.run_sync()
        box_api.fail("GET", "/2.0/folders/0/items", 503, times=1000, as_user=BOB)

        text = await self.full_sync(connector, checkpoints, db, kind)

        assert f"the Box user {BOB}" in text and "@" not in text and "file-1" in db.readable(ALICE_EMAIL)
        await delivered(connector)
        assert len(titled(publish, PROBLEMS)) == 1

    @pytest.mark.parametrize("kind", ["the first", "the platform's"])
    @pytest.mark.parametrize("fault", ["503", "a dropped connection", "429"])
    async def test_an_event_stream_that_does_not_answer_is_told(self, box_api, db, checkpoints, kind, fault) -> None:
        """Without a position in the stream, no change made after this full sync is read until another one reads all."""
        self.two_folders(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        if kind != "the first":
            await connector.run_sync()
        if fault == "a dropped connection":
            box_api.drop("/2.0/events", 1000)
        else:
            box_api.fail("GET", "/2.0/events", int(fault), times=1000,
                         headers={"Retry-After": "1"} if fault == "429" else None)

        text = await self.full_sync(connector, checkpoints, db, kind)
        await delivered(connector)

        assert "event stream" in text and "all of Box again" in text and "The next sync tries again" in text
        assert len(titled(publish, PROBLEMS)) == 1
        assert {"2001", "2002", "2003"} <= db.readable(ALICE_EMAIL) and checkpoints.cursor() is None

    async def test_the_scheduled_runs_after_it_are_counted_as_before(self, box_api, db, checkpoints) -> None:
        self.two_folders(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/folders/1003/items", 503, times=100_000)
        await run_incomplete(connector)
        for run in range(1, INCOMPLETE_RUNS_BEFORE_NOTICE + 1):
            before = len(box_api.requests)
            await connector.run_sync()
            await delivered(connector)
            assert len(titled(publish, "keeps ending")) == (1 if run == INCOMPLETE_RUNS_BEFORE_NOTICE else 0), run
            assert "/2.0/folders/1002/items" not in {r.path for r in box_api.requests[before:]}, "only what is left"

    async def test_a_folder_that_never_answers_makes_the_platform_owe_one_more_full_sync_not_a_chain(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
        self.two_folders(box_api, db)
        connector, _ = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/folders/1003/items", 503, times=100_000)
        owed = []
        for _ in range(4):
            await run_may_fail(platform_full_sync(connector, checkpoints, db))
            owed.append(CONNECTOR_ID in sync_runner._INCOMPLETE_FULL_SYNC_RETRYING)

        assert owed == [True, False, True, False], "each full sync that is asked for owes one, and that one none"
        assert db.live("2001") and db.live("gone")

    @pytest.mark.parametrize("kind", ["the first", "the platform's"])
    @pytest.mark.parametrize("status", [403, 404])
    async def test_a_folder_box_closed_for_good_does_not_fail_it(self, box_api, db, checkpoints, kind, status) -> None:
        self.two_folders(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        if kind != "the first":
            await connector.run_sync()
        box_api.fail("GET", "/2.0/folders/1003/items", status, times=1000, code="forbidden_by_policy")

        await (connector.run_sync() if kind == "the first" else platform_full_sync(connector, checkpoints, db))
        await delivered(connector)

        assert connector.full_sync_coverage().complete is True and sent(publish) == []


class TestNoEmailInNotices:
    async def test_no_email_in_any_notice_or_warning_line(self, box_api, db, checkpoints, caplog) -> None:
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/groups", 403, times=100, code=REFUSED)
        box_api.fail("GET", "/2.0/users", 403, times=100, code=REFUSED)
        with caplog.at_level(logging.WARNING, logger="test.box"):
            await run_failed(connector)
            await delivered(connector)

        blob = " ".join(f"{n['title']} {n['message']}" for n in sent(publish))
        assert sent(publish) and "'Manage users'" in blob
        assert "alice" not in blob.lower() and "csecret" not in blob
        assert_not_logged(caplog.records, "alice", "Alice", "csecret")

    async def test_a_run_error_naming_a_person_and_a_token_url(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        connector._run_sync = AsyncMock(side_effect=RuntimeError(
            f"could not act as {ALICE_EMAIL} at https://api.box.com/2.0/files/1?access_token=tok-secret-9"))

        with pytest.raises(RuntimeError):
            await connector.run_sync()
        await delivered(connector)

        [notice] = sent(publish)
        assert notice["type"] == NotificationType.CONNECTOR_SYNC_ERROR
        assert "tok-secret-9" not in notice["message"] and ALICE_EMAIL not in notice["message"]


def test_a_reconnect_error_is_what_a_refused_run_raises() -> None:
    """The class the platform reads to stop a connector whose credentials are dead (``reports_failed_sync``)."""
    assert issubclass(box_connector.BoxSyncIncompleteError, (SyncIncompleteError, IncompleteSyncError))
    assert not issubclass(ReconnectRequiredError, SyncIncompleteError)


STREAMING = {"stream_type": "admin_logs_streaming"}
ANCHOR = {**STREAMING, "stream_position": "now"}
MARKS_PATH = f"/services/connectors/{CONNECTOR_ID}/box/marks"
DAY_MS = 24 * 3600 * 1000


def staff(box_api: FakeBoxApi, db: FakeBoxRecordsDb, extra: int = 0) -> None:
    """Alice (owns plan.pdf) and Bob, and ``extra`` more accounts u-0, u-1, ..."""
    alice(box_api, db)
    box_api.add_user(BOB, BOB_EMAIL, "Bob Example")
    db.active_emails.add(BOB_EMAIL)
    for n in range(extra):
        box_api.add_user(f"u-{n}", f"user{n}@acme.test", f"User {n}")
        db.active_emails.add(f"user{n}@acme.test")


def root_listings(box_api: FakeBoxApi, as_user: str | None = ALICE, since: int = 0) -> list[str | None]:
    """Who listed a root, one entry a listing: a full walk lists Alice's once."""
    return [r.as_user for r in box_api.requests[since:]
            if r.path == f"/2.0/folders/{ROOT_ID}/items" and (as_user is None or r.as_user == as_user)]


def walks(box_api: FakeBoxApi, since: int = 0) -> int:
    return len(root_listings(box_api, ALICE, since))


def owe(checkpoints: FakeCheckpointStore, *marks: Mark) -> None:
    held = (checkpoints.kv.get(MARKS_PATH) or {}).get("marks") or []
    checkpoints.kv[MARKS_PATH] = {"marks": [*held, *(m.as_value() for m in marks)]}


def pending(checkpoints: FakeCheckpointStore) -> list[str]:
    return sorted(f"{m['kind']}:{m['id']}" for m in (checkpoints.kv.get(MARKS_PATH) or {}).get("marks") or [])


def upload(box_api: FakeBoxApi, item_id: str, owner: str = ALICE) -> None:
    box_api.add_file(item_id, f"{item_id}.pdf", owner)
    box_api.add_event(
        "UPLOAD", {"item_type": "file", "item_id": item_id, "item_name": item_id, "owned_by": {"type": "user", "id": owner}},
        created_by={"type": "user", "id": owner, "login": box_api.users[owner]["login"]},
    )


def refuse_the_stream(box_api: FakeBoxApi) -> None:
    box_api.fail("GET", "/2.0/events", 403, times=1000, code=REFUSED, query=STREAMING)
    box_api.fail("GET", "/2.0/events", 403, times=1000, code=REFUSED, query={"stream_type": "admin_logs"})


class TestWhatTheListsStillRemove:
    """A refused event stream holds the walk and the item changes only the stream shows. The user and group lists need
    no stream, so who Box deletes, deactivates or takes out of a group loses access on the full path too: after a manual
    Full sync (its prep deletes the position) or once the position is past Box's retention."""

    @pytest.mark.parametrize("held_by", ["manual-full-sync", "past-retention"])
    @pytest.mark.parametrize("change", ["deleted", "deactivated", "left-group"])
    async def test_what_box_removes_is_removed_while_the_stream_is_refused(
        self, box_api, db, checkpoints, held_by, change,
    ) -> None:
        if change == "left-group":
            finance(box_api, db)
            reader, item = BOB_EMAIL, "budget"
        else:
            staff(box_api, db, extra=10)  # one account missing of twelve is not "many missing at once"
            box_api.collaborate("file-1", "u-3")
            reader, item = "user3@acme.test", "file-1"
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert item in db.readable(reader)
        refuse_the_stream(box_api)
        await run_may_fail(connector.run_sync())
        if held_by == "manual-full-sync":
            await run_may_fail(platform_full_sync(connector, checkpoints, db))  # the notice's own suggestion
        else:
            checkpoints.cursor()["cursor_updated_at"] -= 15 * DAY_MS
        base = walks(box_api)

        if change == "deleted":
            box_api.delete_user("u-3")
        elif change == "deactivated":
            box_api.set_status("u-3", "inactive")
        else:
            box_api.memberships["g-1"] = [ALICE]
        for _ in range(2):
            told = await run_failed(connector)

        assert walks(box_api) == base, "still no scheduled walk"
        assert item not in db.readable(reader)
        assert "still lose access" in told


class TestARefusedAnchor:
    """Box refuses the position "now" with a 4xx other than 403 and no poll was refused before: the refusal starts the
    streak. One walk, with no anchor to follow, then none: every run says why."""

    @pytest.mark.parametrize("status", [400, 404, 410])
    async def test_an_anchor_refused_with_no_streak_walks_at_most_once(self, box_api, db, checkpoints, status) -> None:
        staff(box_api, db)
        connector = await ready_connector(db, checkpoints)
        box_api.fail("GET", "/2.0/events", status, times=1000, code="invalid_parameter", query=ANCHOR)

        told = [await run_incomplete(connector) for _ in range(4)]

        assert walks(box_api) == 1 and "file-1" in db.records
        assert all("event stream could not be read" in t for t in told)

        box_api.faults.clear()
        await connector.run_sync()
        await connector.run_sync()
        assert walks(box_api) == 2 and checkpoints.cursor()["cursor"] == box_api.stream_head
        assert POLL_REFUSALS_PATH not in checkpoints.kv

    async def test_two_processes_do_not_join_refusals_across_an_answered_poll(self, box_api, db, checkpoints) -> None:
        """Each run reads the streak once: one process's answered poll ends a streak another process counted."""
        staff(box_api, db)
        shared = FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        a = await ready_connector(db, checkpoints, config_service=shared)
        b = await ready_connector(db, checkpoints, config_service=shared)
        await a.run_sync()
        await a.run_sync()
        base = walks(box_api)
        refused = {**STREAMING, "stream_position": checkpoints.cursor()["cursor"]}
        box_api.fail("GET", "/2.0/events", 400, times=1, code="invalid_parameter", query=refused)
        await run_incomplete(b)
        await a.run_sync()
        refused = {**STREAMING, "stream_position": checkpoints.cursor()["cursor"]}
        box_api.fail("GET", "/2.0/events", 400, times=1, code="invalid_parameter", query=refused)
        await run_may_fail(b.run_sync())

        assert walks(box_api) == base, "two refusals with an answered poll between them walked"


class TestOwedOwnerWalks:
    """An owner walk reads everything the owner sees: one of the run's stuck reads, at most two a run, each owner once
    a run whatever reads its marks, and what is left over stays owed."""

    async def test_owner_walks_are_inside_the_stuck_read_budget(self, box_api, db, checkpoints, monkeypatch) -> None:
        staff(box_api, db, extra=4)
        for n in range(4):
            box_api.add_file(f"x-{n}", f"x{n}.pdf", f"u-{n}")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        monkeypatch.setattr(box_events, "STUCK_READS_PER_RUN", 1)
        owners = [ALICE, BOB, "u-0", "u-1", "u-2", "u-3"]
        owe(checkpoints, *(Mark(box_events.OWNER_WALK, o, event_type="STUCK") for o in owners))
        before = len(box_api.requests)

        await run_may_fail(connector.run_sync())

        walked = set(root_listings(box_api, None, before))
        assert len(walked) == 1
        assert len(pending(checkpoints)) == len(owners) - 1, "the rest still owed, not dropped"

    async def test_at_most_two_owner_walks_a_run_and_each_owner_once(self, box_api, db, checkpoints) -> None:
        staff(box_api, db, extra=4)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        owners = [ALICE, BOB, "u-0", "u-1", "u-2", "u-3"]
        owe(checkpoints, *(Mark(box_events.OWNER_WALK, o, event_type="STUCK") for o in owners))

        seen: list[str | None] = []
        for left in (4, 2, 0):
            before = len(box_api.requests)
            await connector.run_sync()
            listed = root_listings(box_api, None, before)
            assert len(listed) == len(set(listed)) == 2
            seen += listed
            assert len(pending(checkpoints)) == left
        assert sorted(seen) == sorted(owners)

    async def test_an_owner_walk_that_keeps_failing_is_tried_less_often(
        self, box_api, db, checkpoints, governor_clock,
    ) -> None:
        staff(box_api, db)
        box_api.add_folder("f-1", "Projects", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        owe(checkpoints, Mark(box_events.OWNER_WALK, ALICE, event_type="STUCK"))
        box_api.fail("GET", "/2.0/folders/f-1/items", 503, times=100000, code="unavailable")

        tried = []
        for run in range(1, 17):
            governor_clock.now += 3600  # past the cool-down of the breaker the 503s opened for Alice
            before = len(box_api.requests)
            await run_may_fail(connector.run_sync())
            if walks(box_api, before):
                tried.append(run)

        assert tried == [1, 3, 7, 15]
        assert pending(checkpoints) == [f"{box_events.OWNER_WALK}:{ALICE}"]

    async def test_a_platform_full_sync_does_not_walk_an_owed_owner_twice(self, box_api, db, checkpoints) -> None:
        staff(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        owe(checkpoints, Mark(box_events.OWNER_WALK, ALICE, event_type="STUCK"))
        before = len(box_api.requests)

        await platform_full_sync(connector, checkpoints, db)

        assert walks(box_api, before) == 1 and pending(checkpoints) == []

    async def test_an_incremental_run_with_the_history_pending_walks_an_owed_owner_once(
        self, box_api, db, checkpoints,
    ) -> None:
        staff(box_api, db)
        box_api.add_folder("f-1", "Projects", ALICE)
        box_api.add_file("file-9", "deep.pdf", ALICE, parent="f-1")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        [history] = [k for k in checkpoints.sync_points if k.endswith("share_history_position")]
        checkpoints.sync_points[history].update({"pending": True, "position": "0"})
        owe(checkpoints, Mark(box_events.OWNER_WALK, ALICE, event_type="STUCK"))
        box_api.fail("GET", "/2.0/folders/f-1/items", 503, times=100000, code="unavailable")  # the walk keeps failing
        before = len(box_api.requests)

        await run_may_fail(connector.run_sync())

        assert walks(box_api, before) == 1 and pending(checkpoints) == [f"{box_events.OWNER_WALK}:{ALICE}"]

    async def test_an_owed_owner_walk_survives_a_run_in_which_box_refuses_the_owner(
        self, box_api, db, checkpoints,
    ) -> None:
        """An earlier mark of Alice's meets Box's 401 As-User: the run cannot act as her, so her walk waits."""
        staff(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_file("file-3", "stuck.pdf", ALICE)  # what the owed owner walk stands for
        box_api.add_file("file-2", "new.pdf", ALICE)
        owe(checkpoints, Mark("item", "file-2", item_type="file", owner=ALICE, event_type="UPLOAD"),
            Mark(box_events.OWNER_WALK, ALICE, event_type="STUCK"))
        box_api.refuse_as_user = {ALICE}
        await run_may_fail(connector.run_sync())
        assert f"{box_events.OWNER_WALK}:{ALICE}" in pending(checkpoints)

        box_api.refuse_as_user = set()
        for _ in range(2):
            await connector.run_sync()
        assert {"file-2", "file-3"} <= set(db.records) and pending(checkpoints) == []


class TestAReadThatMayPass:
    """A read that failed for a reason that may pass keeps what it owes: a list the run needs ends it failed, an item
    stays owed for a later run."""

    async def test_an_upload_whose_owner_box_refuses_once_is_read_later(self, box_api, db, checkpoints) -> None:
        staff(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        upload(box_api, "file-2")
        box_api.refuse_as_user = {ALICE}  # Alice is active: Box's 401 As-User is not its settled answer

        await connector.run_sync()  # owed, as any change Box did not let the run read
        assert pending(checkpoints) == ["item:file-2"] and "file-2" not in db.records

        box_api.refuse_as_user = set()
        await connector.run_sync()
        assert "file-2" in db.records and pending(checkpoints) == []

    async def test_a_group_list_that_fails_on_an_incremental_run_is_told_and_keeps_the_groups(
        self, box_api, db, checkpoints,
    ) -> None:
        finance(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        upload(box_api, "file-2")
        box_api.fail("GET", "/2.0/groups", 503, times=SERVER_TRIES, code="unavailable")

        told = await run_incomplete(connector)

        assert "group list could not be read" in told
        assert "budget" in db.readable(BOB_EMAIL) and pending(checkpoints) == ["item:file-2"]
        await connector.run_sync()
        assert "file-2" in db.records

    async def test_a_throttled_read_does_not_hide_a_refused_scope(self, box_api, db, checkpoints) -> None:
        """A throttled run sends no notice of its own; a scope Box refused in it is still named, without the 429."""
        staff(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/users", 429, times=50, headers={"Retry-After": "1"}, code="rate_limit_exceeded")
        box_api.fail("GET", "/2.0/groups", 403, times=1, code=REFUSED)

        await run_incomplete(connector)
        await delivered(connector)

        [notice] = titled(publish, PROBLEMS)
        assert "'Manage groups' scope" in notice["message"] and "429" not in notice["message"]

    async def test_a_run_throttled_and_nothing_else_sends_no_notice(self, box_api, db, checkpoints) -> None:
        staff(box_api, db)
        connector, publish = await told_connector(box_api, db, checkpoints)
        await connector.run_sync()
        box_api.fail("GET", "/2.0/users", 429, times=50, headers={"Retry-After": "1"}, code="rate_limit_exceeded")

        await run_incomplete(connector)
        await delivered(connector)

        assert titled(publish, PROBLEMS) == []


def as_users(box_api: FakeBoxApi, since: int, *users: str) -> int:
    """Box calls made As-User one of ``users`` since request ``since``: an owner walk's own calls."""
    return len([r for r in box_api.requests[since:] if r.as_user in users])


def refuse_the_marks(
    connector: BoxConnector, *, reads: bool, only: Container[int] | None = None, uses: list[str] | None = None,
) -> Callable[[], None]:
    """The store refuses to give the marks (``reads``) or to keep them, and nothing else, until the answer is called: every
    time, or ``only`` these times (the first is 1). ``uses`` grows by one each time it is asked."""
    config = connector.config_service
    read, write, remove = config.get_config, config.set_config, config.delete_config
    asked = [] if uses is None else uses

    def refused(path: str) -> bool:
        if path != MARKS_PATH:
            return False
        asked.append(path)
        return only is None or len(asked) in only

    async def get_config(path: str, *args: object, **kw: object) -> object:
        if refused(path):
            raise RuntimeError("store unavailable")
        return await read(path, *args, **kw)

    async def set_config(path: str, *args: object, **kw: object) -> bool:
        return False if refused(path) else await write(path, *args, **kw)

    async def delete_config(path: str, *args: object, **kw: object) -> bool:
        if refused(path):
            raise RuntimeError("store unavailable")
        return await remove(path, *args, **kw)

    def answers_again() -> None:
        config.get_config, config.set_config, config.delete_config = read, write, remove

    if reads:
        config.get_config = get_config
    else:
        config.set_config, config.delete_config = set_config, delete_config
    return answers_again


def owner_walk(owner: str, *items: str) -> Mark:
    walk = Mark(box_events.OWNER_WALK, owner, event_type="STUCK", items=list(items))
    walk.owed_at = get_epoch_timestamp_in_ms()
    return walk


def marks(checkpoints: FakeCheckpointStore) -> dict[str, Mark]:
    stored = (checkpoints.kv.get(MARKS_PATH) or {}).get("marks") or []
    return {m.key: m for m in (Mark.from_value(v) for v in stored) if m}


class TestOwnerWalkCalls:
    """Owner walks share a budget of Box calls a run. A walk that reaches it stops there, keeps what it read, and is
    held for a manual Full sync: a walk within the same budget would stop at the same place."""

    BUDGET = 6

    @pytest.fixture(autouse=True)
    def small_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(box_events, "OWNER_WALK_CALLS_PER_RUN", self.BUDGET)
        monkeypatch.setattr(box_connector, "OWNER_WALK_CALLS_PER_RUN", self.BUDGET)

    @staticmethod
    async def wide_root(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
                        files: int, extra: int = 0) -> BoxConnector:
        """New files at Alice's root, each shared with Bob: an owner walk of it costs one listing and a collaborator read
        a file, in order."""
        staff(box_api, db, extra=extra)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        for n in range(files):
            box_api.add_file(f"w-{n:02}", f"w{n:02}.pdf", ALICE)
            box_api.collaborate(f"w-{n:02}", BOB)
        return connector

    async def test_a_walk_that_reaches_the_budget_stops_there_and_tells_the_count(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19", "w-18"))
        before = len(box_api.requests)

        told = await run_incomplete(connector)

        assert as_users(box_api, before, ALICE) <= self.BUDGET
        assert "w-00" in db.records, "what the walk read is applied"
        assert not {"w-18", "w-19"} & set(db.records)
        assert marks(checkpoints)[f"{box_events.OWNER_WALK}:{ALICE}"].held
        assert "2 new or changed Box item(s) wait for a manual Full sync" in told
        assert "w-1" not in told

    async def test_a_held_walk_is_not_walked_again_by_scheduled_runs(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        await run_incomplete(connector)
        before = len(box_api.requests)

        for _ in range(3):
            await run_incomplete(connector)

        assert as_users(box_api, before, ALICE) == 0
        assert marks(checkpoints)[f"{box_events.OWNER_WALK}:{ALICE}"].held

    async def test_every_run_while_a_walk_is_held_says_so_in_the_same_words_told_once_a_window(
        self, box_api, db, checkpoints,
    ) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        publish = with_broker(connector)
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        first = await run_incomplete(connector)

        later = [await run_incomplete(connector) for _ in range(3)]
        await delivered(connector)

        assert "1 new or changed Box item(s) wait for a manual Full sync" in first
        assert later == [first] * 3
        assert len(titled(publish, PROBLEMS)) == 1

    async def test_a_hold_survives_a_restart(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        await run_incomplete(connector)
        restarted = await ready_connector(db, checkpoints, config_service=FakeConfigService(
            CONNECTOR_ID, ccg_config(), checkpoints.kv))
        before = len(box_api.requests)

        told = [await run_incomplete(restarted) for _ in range(2)]

        assert as_users(box_api, before, ALICE) == 0
        assert all("1 new or changed Box item(s) wait for a manual Full sync" in t for t in told)
        assert checkpoints.kv[MARKS_PATH]["marks"][0].get("held") is True

    async def test_a_manual_full_sync_reads_what_a_held_walk_owes(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        await run_incomplete(connector)

        await platform_full_sync(connector, checkpoints, db)

        assert "w-19" in db.records and pending(checkpoints) == []

    async def test_two_owners_share_one_budget(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=2, extra=1)
        for n in range(6):
            box_api.add_file(f"b-{n}", f"b{n}.pdf", BOB)
            box_api.collaborate(f"b-{n}", "u-0")
        owe(checkpoints, owner_walk(ALICE, "w-01"), owner_walk(BOB, "b-5"))
        before = len(box_api.requests)

        await run_may_fail(connector.run_sync())

        assert as_users(box_api, before, ALICE, BOB) <= self.BUDGET
        assert "w-01" in db.records and "b-0" in db.records and "b-5" not in db.records
        left = marks(checkpoints)
        assert list(left) == [f"{box_events.OWNER_WALK}:{BOB}"]
        assert not left[f"{box_events.OWNER_WALK}:{BOB}"].held, "Bob did not have the whole budget: tried again"

    async def test_a_walk_under_the_budget_settles_as_before(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=3)
        owe(checkpoints, owner_walk(ALICE, "w-02"))
        before = len(box_api.requests)

        await connector.run_sync()

        assert 0 < as_users(box_api, before, ALICE) < self.BUDGET
        assert "w-02" in db.records and pending(checkpoints) == []

    async def test_a_walk_that_reaches_what_it_owes_before_the_budget_settles(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-01"))

        await connector.run_sync()

        assert "w-01" in db.records and pending(checkpoints) == []

    async def test_an_owner_after_the_budget_is_spent_waits_without_a_failed_try(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20, extra=1)
        box_api.add_file("b-0", "b0.pdf", BOB)
        box_api.collaborate("b-0", "u-0")
        owe(checkpoints, owner_walk(ALICE, "w-19"), owner_walk(BOB, "b-0"))
        before = len(box_api.requests)

        await run_incomplete(connector)

        assert as_users(box_api, before, BOB) == 0
        bob = marks(checkpoints)[f"{box_events.OWNER_WALK}:{BOB}"]
        assert bob.attempts == 0 and not bob.held

        await run_incomplete(connector)                     # Alice stays held: the run still says so
        assert "b-0" in db.records

    @pytest.mark.parametrize("runs_between", [0, 2])
    async def test_a_manual_full_sync_settles_the_held_walk_of_an_owner_it_does_not_walk(
        self, box_api, db, checkpoints, runs_between,
    ) -> None:
        """Carol can sign in to Box but is no longer a PipesHub user, so the full walk lists Bob's root, not hers; her files
        are shared with Bob. A full walk that read everything every PipesHub user sees owes her nothing more."""
        connector = await self.wide_root(box_api, db, checkpoints, files=0)
        box_api.add_user(CAROL, "carol@acme.test", "Carol Example")
        db.active_emails.add("carol@acme.test")
        await connector.run_sync()
        for n in range(20):
            box_api.add_file(f"c-{n:02}", f"c{n:02}.pdf", CAROL)
            box_api.collaborate(f"c-{n:02}", BOB)
        owe(checkpoints, owner_walk(CAROL, "c-19"))
        await run_incomplete(connector)
        assert marks(checkpoints)[f"{box_events.OWNER_WALK}:{CAROL}"].held and "c-19" not in db.records
        db.active_emails.discard("carol@acme.test")
        for _ in range(runs_between):
            await run_incomplete(connector)

        ended = await runner_outcome(connector, checkpoints, db)
        later = [await run_may_fail(connector.run_sync()) for _ in range(3)]

        assert "c-19" in db.records
        assert ended == "succeeded", "the Full sync the notice asks for succeeds"
        assert marks(checkpoints) == {}
        assert later == [True] * 3

    async def test_a_manual_full_sync_settles_every_owner_walk_it_covers_in_one_run(self, box_api, db, checkpoints) -> None:
        """More owners than a run walks: a whole full walk settles them all at no call, none left for later runs."""
        connector = await self.wide_root(box_api, db, checkpoints, files=0)
        owners = [f"u-out-{n}" for n in range(box_events.OWNER_WALKS_PER_RUN + 2)]
        for owner in owners:
            box_api.add_user(owner, f"{owner}@acme.test", owner)
            box_api.add_file(f"{owner}-f", f"{owner}.pdf", owner)
            box_api.collaborate(f"{owner}-f", BOB)
        owe(checkpoints, *(owner_walk(owner, f"{owner}-f") for owner in owners))

        assert await runner_outcome(connector, checkpoints, db) == "succeeded"

        assert marks(checkpoints) == {}
        assert {f"{owner}-f" for owner in owners} <= set(db.records)

    async def test_a_full_sync_that_misses_a_folder_clears_the_hold_and_the_walk_settles_after(
        self, box_api, db, checkpoints,
    ) -> None:
        """Its walk is not whole, so it settles no owner walk itself; it clears the hold, and the walk settles later."""
        box_api.add_folder("bf", "Bob's folder", BOB)
        box_api.add_file("bf-1", "bf1.pdf", BOB, parent="bf")
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        await run_incomplete(connector)
        box_api.fail("GET", "/2.0/folders/bf/items", 503, times=100000, code="unavailable")

        await runner_outcome(connector, checkpoints, db)
        assert not marks(checkpoints)[f"{box_events.OWNER_WALK}:{ALICE}"].held
        box_api.faults.clear()
        told = [await run_may_fail(connector.run_sync()) for _ in range(6)]

        assert "w-19" in db.records and told[-1] and pending(checkpoints) == []
        assert "wait for a manual Full sync" not in "\n".join(connector.run_state.problems)

    async def test_calls_made_meanwhile_by_other_work_do_not_hold_a_walk(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        monkeypatch.setattr(box_events, "OWNER_WALK_CALLS_PER_RUN", 30)
        connector = await self.wide_root(box_api, db, checkpoints, files=12)
        owe(checkpoints, owner_walk(ALICE, "w-11"))

        def content_fetches() -> None:
            # 20 content fetches (one governed call each) finish in the same process while the walk reads w-03's list.
            connector.governor.calls_made += 20

        box_api.flip("/2.0/files/w-03/collaborations", ALICE, content_fetches)
        before = len(box_api.requests)

        await connector.run_sync()

        assert as_users(box_api, before, ALICE) < 30
        assert "w-11" in db.records and pending(checkpoints) == []

    @pytest.mark.parametrize("leaves", ["deactivated", "deleted"])
    async def test_a_held_owner_who_leaves_box_is_settled_without_a_full_sync(
        self, box_api, db, checkpoints, leaves,
    ) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        await run_incomplete(connector)
        if leaves == "deleted":
            del box_api.users[ALICE]
        else:
            box_api.set_status(ALICE, "inactive")
        before = len(box_api.requests)

        await run_may_fail(connector.run_sync())

        assert as_users(box_api, before, ALICE) == 0
        assert f"{box_events.OWNER_WALK}:{ALICE}" not in marks(checkpoints)
        card = [i.message for i in connector.last_action_items or [] if i.code == box_events.UNREAD_ITEM]
        assert not any("wait for a manual Full sync" in m for m in card)

    async def held_alice(self, box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
        """Alice's 20 files are shared with Bob; her walk reached the budget at the first few and is held for the rest."""
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        await run_incomplete(connector)
        assert marks(checkpoints)[f"{box_events.OWNER_WALK}:{ALICE}"].held
        assert 0 < len(self.wide_files(db)) < 20
        return connector

    @staticmethod
    def wide_files(db: FakeBoxRecordsDb) -> set[str]:
        """Alice's shared files that Bob reads."""
        return {i for i in db.readable(BOB_EMAIL) if i.startswith("w-")}

    async def test_a_held_owner_made_inactive_with_content_kept_available_stays_held_and_told(
        self, box_api, db, checkpoints,
    ) -> None:
        connector = await self.held_alice(box_api, db, checkpoints)
        box_api.set_status(ALICE, "inactive", keep_available=True)

        told = [await run_incomplete(connector) for _ in range(3)]

        assert all("1 new or changed Box item(s) wait for a manual Full sync" in t for t in told)
        assert await runner_outcome(connector, checkpoints, db) == "succeeded"
        assert len(self.wide_files(db)) == 20, "the Full sync the notice asks for reads them as Bob"
        assert marks(checkpoints) == {}
        await connector.run_sync()

    async def test_the_owed_walk_of_an_owner_box_deactivated_waits_and_is_told_while_box_shows_the_content(
        self, box_api, db, checkpoints,
    ) -> None:
        """Not held at the budget: no run can make the walk, so none tries it, and every run says so in the same words."""
        connector = await self.wide_root(box_api, db, checkpoints, files=3)
        publish = with_broker(connector)
        owe(checkpoints, owner_walk(ALICE, "w-01", "w-02"))
        box_api.set_status(ALICE, "inactive", keep_available=True)
        before = len(box_api.requests)

        told = [await run_incomplete(connector) for _ in range(3)]
        await delivered(connector)

        assert as_users(box_api, before, ALICE) == 0
        assert "2 new or changed Box item(s) wait for a manual Full sync: their owner can no longer sign in" in told[0]
        assert told == [told[0]] * 3 and len(titled(publish, PROBLEMS)) == 1
        card = [i.message for i in connector.last_action_items or [] if i.code == box_events.UNREAD_ITEM]
        assert card and "2 item(s) wait for a manual Full sync: their owner can no longer sign in" in card[0]
        owed = marks(checkpoints)[f"{box_events.OWNER_WALK}:{ALICE}"]
        assert owed.attempts == 0 and not owed.held

        assert await runner_outcome(connector, checkpoints, db) == "succeeded"
        assert self.wide_files(db) == {"w-00", "w-01", "w-02"} and marks(checkpoints) == {}

    async def test_a_held_owner_made_inactive_with_content_hidden_settles_and_is_read_once_active(
        self, box_api, db, checkpoints,
    ) -> None:
        connector = await self.held_alice(box_api, db, checkpoints)
        box_api.set_status(ALICE, "inactive")

        await run_may_fail(connector.run_sync())

        assert self.wide_files(db) == set() and marks(checkpoints) == {}
        box_api.set_status(ALICE, "active")
        await connector.run_sync()
        assert len(self.wide_files(db)) == 20

    async def test_an_owner_active_again_is_read_by_the_restore_and_the_hold_ends(self, box_api, db, checkpoints) -> None:
        connector = await self.held_alice(box_api, db, checkpoints)
        box_api.set_status(ALICE, "inactive", keep_available=True)
        await run_incomplete(connector)
        box_api.set_status(ALICE, "active")
        before = len(box_api.requests)

        await connector.run_sync()

        assert len(self.wide_files(db)) == 20 and marks(checkpoints) == {}
        assert len(root_listings(box_api, ALICE, before)) == 1, "the restore read all of it: no owner walk follows"

    @staticmethod
    def deactivate_alice_at(box_api: FakeBoxApi, path: str, *, keep_available: bool) -> None:
        """Box deactivates Alice when a call for ``path`` as her arrives, and refuses her from that call on."""
        def deactivate() -> None:
            box_api.set_status(ALICE, "inactive", keep_available=keep_available)
            box_api.deactivate(ALICE)

        box_api.flip(path, ALICE, deactivate)

    @pytest.mark.parametrize("cut_short", ["failed-read", "deactivated-again"])
    async def test_a_restore_cut_short_ends_no_hold(self, box_api, db, checkpoints, cut_short) -> None:
        connector = await self.held_alice(box_api, db, checkpoints)
        box_api.set_status(ALICE, "inactive", keep_available=True)
        await run_incomplete(connector)
        box_api.set_status(ALICE, "active")
        if cut_short == "failed-read":
            box_api.fail("GET", "/2.0/files/w-19/collaborations", 503, times=100000, code="unavailable")
        else:
            self.deactivate_alice_at(box_api, "/2.0/files/w-10/collaborations", keep_available=True)

        told = await run_incomplete(connector)

        assert "1 new or changed Box item(s) wait for a manual Full sync" in told
        assert f"{box_events.OWNER_WALK}:{ALICE}" in marks(checkpoints)

    async def test_an_owner_deactivated_during_the_walk_leaves_it_owed(self, box_api, db, checkpoints, monkeypatch) -> None:
        """Box refuses every call as an account it deactivated, which reads as a settled answer: the walk ends early
        with nothing failed."""
        monkeypatch.setattr(box_events, "OWNER_WALK_CALLS_PER_RUN", 100)
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        self.deactivate_alice_at(box_api, "/2.0/files/w-03/collaborations", keep_available=True)

        told = await run_incomplete(connector)

        assert "w-19" not in db.records
        assert "1 new or changed Box item(s) wait for a manual Full sync: their owner can no longer sign in" in told

    async def test_an_owner_whose_content_box_hides_during_the_walk_settles_it(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """From then on Box shows no one what the walk did not reach."""
        monkeypatch.setattr(box_events, "OWNER_WALK_CALLS_PER_RUN", 100)
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        self.deactivate_alice_at(box_api, "/2.0/files/w-03/collaborations", keep_available=False)

        await connector.run_sync()

        assert "w-00" in db.records and "w-19" not in db.records, "the walk was under way"
        assert self.wide_files(db) == set() and pending(checkpoints) == []

    async def test_an_owner_missing_with_many_others_keeps_the_owed_walk(self, box_api, db, checkpoints) -> None:
        """So many accounts missing at once may be a list Box cut short: they keep their access until the lists agree, and
        what is owed for them waits as long."""
        connector = await self.wide_root(box_api, db, checkpoints, files=3, extra=100)
        owe(checkpoints, owner_walk(ALICE, "w-02"))
        gone = {u: box_api.users.pop(u) for u in (ALICE, *(f"u-{n}" for n in range(12)))}

        await run_may_fail(connector.run_sync())
        assert pending(checkpoints) == [f"{box_events.OWNER_WALK}:{ALICE}"]

        box_api.users.update(gone)
        await run_may_fail(connector.run_sync())
        assert "w-02" in self.wide_files(db) and pending(checkpoints) == []

    async def test_a_partial_user_list_keeps_the_owed_walk_of_an_owner_it_left_out(self, box_api, db, checkpoints) -> None:
        """Bob is listed first: a user list that fails on its second page leaves Alice out."""
        box_api.add_user(BOB, BOB_EMAIL, "Bob Example")
        db.active_emails.add(BOB_EMAIL)
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_file("a-new", "a-new.pdf", ALICE)
        owe(checkpoints, owner_walk(ALICE, "a-new"))
        box_api.page_cap["/2.0/users"] = 1
        box_api.fail("GET", "/2.0/users", 503, times=100000, code="unavailable", query={"marker": "1"})

        assert await runner_outcome(connector, checkpoints, db) == "partial"

        assert "a-new" not in db.records and pending(checkpoints) == [f"{box_events.OWNER_WALK}:{ALICE}"]
        box_api.faults.clear()
        await run_may_fail(connector.run_sync())
        assert "a-new" in db.records

    async def test_a_partial_user_list_asks_for_no_full_sync_for_an_owner_whose_content_is_hidden(
        self, box_api, db, checkpoints,
    ) -> None:
        """Alice is listed first, unable to sign in and her content hidden from everyone: a Full sync would read none of
        it. The list fails after her, so her walk waits for a whole one."""
        connector = await self.wide_root(box_api, db, checkpoints, files=1)
        owe(checkpoints, owner_walk(ALICE, "w-00"))
        box_api.set_status(ALICE, "inactive")
        box_api.page_cap["/2.0/users"] = 1
        box_api.fail("GET", "/2.0/users", 503, times=100000, code="unavailable", query={"marker": "1"})

        told = await run_incomplete(connector)

        assert "user list could not be read" in told and "wait for a manual Full sync" not in told
        assert pending(checkpoints) == [f"{box_events.OWNER_WALK}:{ALICE}"]

    @pytest.mark.parametrize(("skipped", "owed_at", "covered"), [
        ((), 200, True), (("u-2",), 200, True), (("u-1",), 200, False), (("u-1",), 100, True), ((None,), 200, False),
    ], ids=["none", "of-another-owner", "of-this-owner", "of-this-owner-owed-before", "of-an-unknown-owner"])
    async def test_a_full_walk_that_skipped_roots_covers_their_owners_only_for_what_was_owed_before_it(
        self, db, checkpoints, skipped, owed_at, covered,
    ) -> None:
        connector = await ready_connector(db, checkpoints)
        connector._full_walk_covered, connector._full_walk_started_at = True, 100
        connector._owners_skipped = frozenset(skipped)
        mark = owner_walk("u-1", "item-1")
        mark.owed_at = owed_at

        assert box_events.EventReconciler(connector)._covered(mark) is covered

    def test_an_owner_walk_an_earlier_version_stored_counts_as_owed_when_it_is_loaded(self) -> None:
        """Without a date it could be newer than the roots a resumed walk skips."""
        stored = owner_walk("u-1", "x-1").as_value()
        del stored["owed_at"]
        before = get_epoch_timestamp_in_ms()

        assert Mark.from_value(stored).owed_at >= before

    @pytest.mark.parametrize(("owner_named", "calls"), [(True, 6), (False, 13)], ids=["owner-named", "owner-not-named"])
    async def test_a_resumed_walk_does_not_settle_the_walk_of_an_owner_whose_root_it_skipped(
        self, box_api, db, checkpoints, owner_named, calls,
    ) -> None:
        """The full walk stops after u-1's root; u-1 adds a file there and a walk is owed for it. The next run resumes
        past that root, so it did not read the file. Where Box names no owner for it, the root may be anyone's."""
        three_users(box_api, db)
        if not owner_named:                                     # such roots are walked last, in the order of their ids
            box_api.add_folder("fold-last", "Last", "u-3")
            box_api.unnamed_owners.update({"fold-u-1", "fold-last"})
        connector = await ready_connector(db, checkpoints)
        connector._walk_budget = calls_allowed(calls)
        await run_may_fail(connector.run_sync())
        finished = checkpoints.kv[WALK_KEY]["completed_roots"]
        assert finished[-1] == "fold-u-1", finished
        box_api.add_file("new-1", "new.txt", "u-1", parent="fold-u-1")
        owe(checkpoints, owner_walk("u-1", "new-1"))
        connector._walk_budget = None
        before = len(box_api.requests)

        await run_may_fail(connector.run_sync())

        *resumed, last = listed_folders(box_api, since=before)
        assert resumed and not set(resumed) & set(finished) and last == "fold-u-1", "the walk resumed, then u-1's own"
        assert "new-1" in db.records and pending(checkpoints) == []

    async def test_a_full_sync_split_over_runs_settles_what_was_owed_before_it_began(
        self, box_api, db, checkpoints,
    ) -> None:
        """Otherwise a Full sync too large for one run would never end a hold: each part of it skips the roots before."""
        three_users(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_file("new-1", "new.txt", "u-1", parent="fold-u-1")
        held = owner_walk("u-1", "new-1")
        held.held = True
        owe(checkpoints, held)
        connector._walk_budget = calls_allowed(7)
        await runner_outcome(connector, checkpoints, db)
        assert "new-1" in db.records and pending(checkpoints) == [f"{box_events.OWNER_WALK}:u-1"]
        connector._walk_budget = None
        before = len(box_api.requests)

        await connector.run_sync()

        assert sorted(listed_folders(box_api, since=before)) == ["fold-u-2", "fold-u-3"]
        assert pending(checkpoints) == []

    async def test_a_full_sync_with_a_failed_member_list_settles_no_owner_walk(self, box_api, db, checkpoints) -> None:
        """Every root is walked to its end, but one group's members could not be read: what is shared with that group may
        be written without it."""
        connector = await self.wide_root(box_api, db, checkpoints, files=0)
        box_api.add_user(CAROL, "carol@acme.test", "Carol Example")
        db.active_emails.add("carol@acme.test")
        box_api.add_group("g-1", "Finance", (ALICE, BOB))
        for n in range(20):
            box_api.add_file(f"c-{n:02}", f"c{n:02}.pdf", CAROL)
            box_api.collaborate(f"c-{n:02}", BOB)
        owe(checkpoints, owner_walk(CAROL, "c-19"))
        box_api.fail("GET", "/2.0/groups/g-1/memberships", 503, times=SERVER_TRIES)

        assert await runner_outcome(connector, checkpoints, db) == "partial"

        assert pending(checkpoints) == [f"{box_events.OWNER_WALK}:{CAROL}"]
        assert await runner_outcome(connector, checkpoints, db) == "succeeded"
        assert pending(checkpoints) == []

    @pytest.mark.parametrize("status", [503, 429])
    async def test_a_page_fault_in_a_full_sync_keeps_the_owed_item(self, box_api, db, checkpoints, status) -> None:
        """Bob's folder lists 5 files a page; the walk owed for its last file is his."""
        staff(box_api, db)
        box_api.add_folder("bf", "Bob's folder", BOB)
        for n in range(9):
            box_api.add_file(f"bf-{n:02}", f"bf{n:02}.pdf", BOB, parent="bf")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_file("bf-09", "bf09.pdf", BOB, parent="bf")
        owe(checkpoints, owner_walk(BOB, "bf-09"))
        box_api.page_cap["/2.0/folders/bf/items"] = 5
        box_api.fail("GET", "/2.0/folders/bf/items", status, times=100000, code="staged", query={"marker": "5"},
                     headers={"Retry-After": "1"})

        await runner_outcome(connector, checkpoints, db)

        assert "bf-09" not in db.records and pending(checkpoints) == [f"{box_events.OWNER_WALK}:{BOB}"]
        box_api.faults.clear()
        for _ in range(3):
            await run_may_fail(connector.run_sync())
        assert "bf-09" in db.records and pending(checkpoints) == []

    async def test_one_refused_share_list_in_a_full_sync_keeps_the_share(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=1)
        owe(checkpoints, owner_walk(ALICE, "w-00"))
        box_api.fail("GET", "/2.0/files/w-00/collaborations", 403, times=1, code=REFUSED)

        await runner_outcome(connector, checkpoints, db)

        assert self.wide_files(db) == {"w-00"} and pending(checkpoints) == []

    async def test_a_full_sync_settles_the_walk_of_an_owner_whose_group_share_a_member_lists(
        self, box_api, db, checkpoints,
    ) -> None:
        """Carol is not a PipesHub user; her file is shared with a group Bob is in, so his root lists it."""
        box_api.resolves_groups = True
        connector = await self.wide_root(box_api, db, checkpoints, files=0)
        box_api.add_user(CAROL, "carol@acme.test", "Carol Example")
        box_api.add_group("g-1", "Finance", (BOB, CAROL))
        box_api.add_file("c-new", "c-new.pdf", CAROL)
        box_api.collaborate("c-new", "g-1", kind="group")
        owe(checkpoints, owner_walk(CAROL, "c-new"))

        assert await runner_outcome(connector, checkpoints, db) == "succeeded"

        assert "c-new" in db.readable(BOB_EMAIL) and pending(checkpoints) == []

    @pytest.mark.parametrize("full", [False, True], ids=["incremental", "full"])
    async def test_an_unreadable_mark_store_is_told_and_counts_no_held_items(
        self, box_api, db, checkpoints, full,
    ) -> None:
        connector = await self.held_alice(box_api, db, checkpoints)
        owed, cursor = pending(checkpoints), checkpoints.cursor()["cursor"]
        upload(box_api, "b-new", owner=BOB)
        answers_again = refuse_the_marks(connector, reads=True)

        if full:
            assert await runner_outcome(connector, checkpoints, db) == "partial"
            assert not connector.full_sync_coverage().complete
            told = "\n".join(connector.run_state.problems)
        else:
            told = await run_incomplete(connector)
            assert "b-new" not in db.records and checkpoints.cursor()["cursor"] == cursor

        assert "could not read or save its own list of the Box changes" in told
        assert "wait for a manual Full sync" not in told
        assert pending(checkpoints) == owed
        answers_again()
        await run_may_fail(connector.run_sync())
        assert "b-new" in db.records

    async def test_marks_that_cannot_be_saved_fail_the_run_and_the_next_one_applies_the_change(
        self, box_api, db, checkpoints,
    ) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=0)
        cursor = checkpoints.cursor()["cursor"]
        upload(box_api, "a-new")
        answers_again = refuse_the_marks(connector, reads=False)

        told = await run_incomplete(connector)

        assert "could not read or save its own list of the Box changes" in told
        assert checkpoints.cursor()["cursor"] == cursor
        answers_again()
        await connector.run_sync()
        assert "a-new" in db.records and checkpoints.cursor()["cursor"] != cursor

    @pytest.mark.parametrize("reads", [True, False], ids=["read", "save"])
    async def test_a_run_whose_mark_store_fails_once_says_so_or_applied_its_changes(
        self, box_api, db, checkpoints, reads,
    ) -> None:
        """Each read (or save) of the marks in an incremental run is refused in turn, one a run. Alice's walk is held
        throughout, so a run always has something to tell."""
        connector = await self.held_alice(box_api, db, checkpoints)
        said_so = 0
        for nth in range(1, 20):
            upload(box_api, f"b-{nth}", owner=BOB)
            cursor, uses = checkpoints.cursor()["cursor"], []
            answers_again = refuse_the_marks(connector, reads=reads, only={nth}, uses=uses)

            told = await run_incomplete(connector)

            answers_again()
            said = "could not read or save its own list of the Box changes" in told
            assert said or "wait for a manual Full sync" in told
            assert said or (f"b-{nth}" in db.records and checkpoints.cursor()["cursor"] != cursor), nth
            if len(uses) < nth:
                break
            said_so += said
            await run_incomplete(connector)
            assert f"b-{nth}" in db.records
        assert len(uses) < nth and said_so >= 2

    @pytest.mark.parametrize(("reads", "together"), [(True, 1), (True, 2), (False, 1)], ids=["read", "two-reads", "save"])
    async def test_a_full_sync_whose_mark_store_fails_once_says_so_or_read_everything(
        self, box_api, db, checkpoints, reads, together,
    ) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=2)
        box_api.add_event("COLLABORATION_INVITE", {
            "type": "collaboration", "id": box_api.collaborations["w-00"][0]["id"], "item": {"type": "file", "id": "w-00"},
            "accessible_by": {"type": "user", "id": BOB, "login": BOB_EMAIL},
        }, created_by={"type": "user", "id": ALICE, "login": ALICE_EMAIL})
        said_so = 0
        for nth in range(1, 20):
            owe(checkpoints, owner_walk(ALICE, "w-01"))
            uses = []
            answers_again = refuse_the_marks(connector, reads=reads, only=range(nth, nth + together), uses=uses)

            reason = await runner_outcome(connector, checkpoints, db)

            answers_again()
            told = "\n".join(connector.run_state.problems)
            assert (reason != "succeeded") == bool(told), nth
            assert told or connector.full_sync_coverage().complete, nth
            assert self.wide_files(db) == {"w-00", "w-01"}
            if len(uses) < nth:
                break
            said_so += "could not read or save its own list of the Box changes" in told
            # The first goes on from what the one before finished, so it does not cover everything by itself.
            assert await runner_outcome(connector, checkpoints, db) != "failed"
            assert await runner_outcome(connector, checkpoints, db) == "succeeded"
        assert len(uses) < nth and said_so >= 1

    async def test_a_held_run_applies_other_changes_and_moves_the_stream_on(self, box_api, db, checkpoints) -> None:
        connector = await self.held_alice(box_api, db, checkpoints)
        cursor = checkpoints.cursor()["cursor"]
        upload(box_api, "b-new", owner=BOB)

        await run_incomplete(connector)

        assert "b-new" in db.records and checkpoints.cursor()["cursor"] != cursor
        before = len(box_api.requests)
        await run_incomplete(connector)
        assert not [r for r in box_api.requests[before:] if r.path == "/2.0/files/b-new"]
        assert root_listings(box_api, None, before) == []

    async def test_the_held_text_changes_with_the_count_and_is_told_again(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20, extra=1)
        publish = with_broker(connector)
        for n in range(20):
            box_api.add_file(f"b-{n:02}", f"b{n:02}.pdf", BOB)
            box_api.collaborate(f"b-{n:02}", "u-0")
        owe(checkpoints, owner_walk(ALICE, "w-19"), owner_walk(BOB, "b-19"))

        told = [await run_incomplete(connector) for _ in range(5)]
        await delivered(connector)

        assert "1 new or changed Box item(s) wait" in told[0] and "2 new or changed Box item(s) wait" in told[-1]
        assert len(titled(publish, PROBLEMS)) == len(set(told)) == 2

    async def test_calls_made_meanwhile_by_other_work_leave_the_next_owner_the_rest_of_the_budget(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        monkeypatch.setattr(box_events, "OWNER_WALK_CALLS_PER_RUN", 30)
        connector = await self.wide_root(box_api, db, checkpoints, files=5)
        box_api.add_file("b-0", "b0.pdf", BOB)
        owe(checkpoints, owner_walk(ALICE, "w-04"), owner_walk(BOB, "b-0"))

        def content_fetches() -> None:
            connector.governor.calls_made += 100

        box_api.flip("/2.0/files/w-03/collaborations", ALICE, content_fetches)

        await connector.run_sync()

        assert {"w-04", "b-0"} <= set(db.records) and pending(checkpoints) == []

    async def test_an_owner_left_with_part_of_the_budget_is_held_once_it_has_all_of_it(
        self, box_api, db, checkpoints,
    ) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=0, extra=1)
        box_api.add_file("a-0", "a0.pdf", ALICE)
        for n in range(20):
            box_api.add_file(f"b-{n:02}", f"b{n:02}.pdf", BOB)
        owe(checkpoints, owner_walk(ALICE, "a-0"), owner_walk(BOB, "b-19"))
        before = len(box_api.requests)

        for _ in range(5):
            await run_may_fail(connector.run_sync())

        assert "a-0" in db.records and f"{box_events.OWNER_WALK}:{ALICE}" not in marks(checkpoints)
        assert marks(checkpoints)[f"{box_events.OWNER_WALK}:{BOB}"].held
        assert as_users(box_api, before, BOB) <= 2 * self.BUDGET + 2

    async def test_a_step_that_pages_goes_past_the_budget_by_at_most_its_pages(self, box_api, db, checkpoints) -> None:
        """The budget is asked before each step; one collaborator list, however many pages, is one step."""
        connector = await self.wide_root(box_api, db, checkpoints, files=0, extra=20)
        for n in range(4):
            box_api.add_file(f"w-{n}", f"w{n}.pdf", ALICE)
        for n in range(20):
            box_api.collaborate("w-3", f"u-{n}")
        box_api.page_cap["/2.0/files/w-3/collaborations"] = 1
        owe(checkpoints, owner_walk(ALICE, "w-zz"))
        before = len(box_api.requests)

        await run_may_fail(connector.run_sync())

        pages = len([r for r in box_api.requests[before:] if r.path == "/2.0/files/w-3/collaborations"])
        assert pages >= 20
        assert as_users(box_api, before, ALICE) <= self.BUDGET + pages

    async def test_two_runs_at_once_each_spend_their_own_budget(self, box_api, db, checkpoints) -> None:
        """Pins a known limit: the budget is a process's. Two processes of one connector at once (only when the
        platform's lease fails) may each walk the owner within their own budget, never more."""
        a = await self.wide_root(box_api, db, checkpoints, files=20)
        b = await ready_connector(db, checkpoints, config_service=FakeConfigService(CONNECTOR_ID, ccg_config(),
                                                                                    checkpoints.kv))
        owe(checkpoints, owner_walk(ALICE, "w-19"))
        before = len(box_api.requests)

        await asyncio.gather(run_may_fail(a.run_sync()), run_may_fail(b.run_sync()))

        assert as_users(box_api, before, ALICE) <= 2 * (self.BUDGET + 1)
        assert marks(checkpoints)[f"{box_events.OWNER_WALK}:{ALICE}"].held

    async def test_an_owner_walk_owed_by_a_stuck_item_records_the_item(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=0)
        box_api.add_file("x-1", "x1.pdf", ALICE)
        box_api.fail("GET", "/2.0/files/x-1", 503, times=100000, code="unavailable")
        owe(checkpoints, Mark("item", "x-1", item_type="file", owner=ALICE, event_type="UPLOAD",
                              attempts=box_events.STUCK_ATTEMPTS_BEFORE_WALK - 1,
                              waited=2 ** box_events.STUCK_SPACING_STEPS))
        before = get_epoch_timestamp_in_ms()

        await run_may_fail(connector.run_sync())

        stored = {m["id"]: m for m in checkpoints.kv[MARKS_PATH]["marks"]}
        assert "x-1" not in stored
        assert stored[ALICE]["items"] == ["x-1"] and stored[ALICE]["owed_at"] >= before

    async def test_the_card_counts_the_items_a_held_walk_waits_for(self, box_api, db, checkpoints) -> None:
        connector = await self.wide_root(box_api, db, checkpoints, files=20)
        owe(checkpoints, owner_walk(ALICE, "w-19", "w-18"))
        await run_incomplete(connector)

        await run_incomplete(connector)

        card = [i.message for i in connector.last_action_items or [] if i.code == box_events.UNREAD_ITEM]
        assert card and "2 item(s) wait for a manual Full sync" in card[0]

    async def test_a_finished_walk_with_a_failed_read_is_tried_again_though_it_reached_its_items(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """Only a walk the budget stopped settles on reaching its items: one that ran to its end with a failed read is
        tried again, since that read has no other retry."""
        monkeypatch.setattr(box_events, "OWNER_WALK_CALLS_PER_RUN", 30)
        connector = await self.wide_root(box_api, db, checkpoints, files=3)
        box_api.fail("GET", "/2.0/files/w-02/collaborations", 503, times=100000, code="unavailable")
        owe(checkpoints, owner_walk(ALICE, "w-00"))

        await run_may_fail(connector.run_sync())

        assert "w-00" in db.records
        left = marks(checkpoints)[f"{box_events.OWNER_WALK}:{ALICE}"]
        assert left.attempts == 1 and not left.held


async def runner_outcome(connector: BoxConnector, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb) -> str:
    """A manual Full sync as the platform runs one: how it stored its end."""
    checkpoints.sync_points.clear()
    graph = runner_graph(db)
    await run_may_fail(run_sync_task(connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"),
                                     start_status=AppStatus.FULL_SYNCING.value))
    return stored_outcome(graph)


class TestOwnerWalkCallsAtTheRealBudget:
    @pytest.mark.timeout(600)
    async def test_two_owners_who_see_a_large_tree_stay_inside_the_budget(self, box_api, db, checkpoints) -> None:
        """The shipped budget: Alice's folder of 31 x 100 files is shared with Bob, so each owner's walk of it costs
        about 3,100 calls; both are owed a walk. One owner is walked a run, each within the budget, then both wait."""
        staff(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        before = len(box_api.requests)
        await connector.run_sync()
        quiet = len(box_api.requests) - before
        box_api.add_folder("co", "Company", ALICE)
        box_api.collaborate("co", BOB, kind="user")
        for d in range(31):
            box_api.add_folder(f"d-{d:02}", f"Team {d:02}", ALICE, parent="co")
            for f in range(100):
                box_api.add_file(f"f-{d:02}-{f:03}", f"doc {d:02} {f:03}.pdf", ALICE, parent=f"d-{d:02}")
        owe(checkpoints, owner_walk(ALICE, "f-30-099"), owner_walk(BOB, "f-30-098"))
        budget = box_events.OWNER_WALK_CALLS_PER_RUN
        rows = []
        for _ in range(3):
            before, counted = len(box_api.requests), connector.governor.calls_made
            await run_incomplete(connector)
            calls = len([r for r in box_api.requests[before:] if r.path != "/oauth2/token"])
            rows.append((calls, connector.governor.calls_made - counted, as_users(box_api, before, ALICE),
                         as_users(box_api, before, BOB), sorted(k for k, m in marks(checkpoints).items() if m.held)))

        for calls, counted, alice_calls, bob_calls, _ in rows:
            assert alice_calls + bob_calls <= budget + 1
            assert calls <= quiet + budget + 1 and counted == calls
        assert rows[0][3] == 0 and rows[0][4] == [f"{box_events.OWNER_WALK}:{ALICE}"]
        assert rows[1][4] == [f"{box_events.OWNER_WALK}:{ALICE}", f"{box_events.OWNER_WALK}:{BOB}"]
        assert rows[2][2] == rows[2][3] == 0
