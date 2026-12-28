"""What the connector's card says after a Box sync that did not read everything.

The card takes its headline and its advice from the code the runner stores for the run, and shows the run's own text under
them. A run that ended as partial is "incomplete": everything else was synced, and the next sync tries the missing part again.
An admin who reads that while a permission is missing waits for ever, so such a run ends as failed.

Every run goes through the platform's runner, and the card is put together from the fields the runner stores at its end.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, NamedTuple

import pytest
from box_behaviour_fakes import CONNECTOR_ID, ready_connector
from box_walk_worlds import runner_graph
from test_box_full_sync_behaviour import teams
from test_box_notices_behaviour import (
    ALICE,
    ALICE_EMAIL,
    BOB,
    BOB_EMAIL,
    REFUSED,
    alice,
    owe,
    owner_walk,
    refuse_the_marks,
    staff,
)

from app.config.constants.arangodb import AppStatus
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.connector.failure_notices import (
    ReconnectRequiredError,
    SyncIncompleteError,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_progress import parse_run_history
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.box import connector as box_connector
from app.connectors.sources.box import events as box_events

if TYPE_CHECKING:
    from box_behaviour_fakes import FakeBoxRecordsDb, FakeCheckpointStore

    from app.connectors.sources.box.connector import BoxConnector

# The headline and the advice the web interface has for each code (frontend/lib/i18n/locales/en-US.json,
# workspace.connectors.progress.error). It shows a partial run that says nothing itself as "incomplete".
WORDS = {
    "auth": "Box rejected the sign-in. Reconnect the account in this connector's settings. If it keeps failing, an admin "
            "may need to approve the app or its permissions.",
    "permission": "PipesHub can't access part of Box. Give the connected account access to what this connector should "
                  "read, then sync again.",
    "incomplete": "Part of Box couldn't be read. Everything else was synced. The next sync tries the missing part again.",
}


class Card(NamedTuple):
    outcome: str
    says: str
    owes_a_full_sync: bool = False


UP_TO_DATE = Card("succeeded", "")


def incomplete(says: str, *, owes_a_full_sync: bool = False) -> Card:
    return Card("partial", f"{WORDS['incomplete']} Details: {says}", owes_a_full_sync)


async def sync(connector: BoxConnector, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb, *, full: bool) -> Card:
    """One sync as the platform runs it, and what the card then says. A full sync's prep deletes every sync point."""
    if full:
        checkpoints.sync_points.clear()
    graph = runner_graph(db)
    status = AppStatus.FULL_SYNCING if full else AppStatus.SYNCING
    with contextlib.suppress(SyncIncompleteError, ReconnectRequiredError):
        await run_sync_task(connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"), start_status=status.value)
    stored: dict = {}
    for write in graph.update_node.await_args_list:
        stored.update(write.args[2])
    assert stored["status"] == AppStatus.IDLE.value, "the run did not end"
    run = parse_run_history(stored[ConnectorStateKeys.SYNC_RUNS])[0]
    error = run.get("error") or ({"code": "incomplete"} if run["outcome"] == "partial" else None)
    says = "" if error is None else WORDS[error["code"]] + (f" Details: {error['detail']}" if error.get("detail") else "")
    return Card(run["outcome"], says, bool(stored.get(ConnectorStateKeys.PENDING_FULL_SYNC)))


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BaseConnector, "_notification_cache", {})
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


@pytest.fixture(params=[False, True], ids=["hourly", "full"])
def full(request: pytest.FixtureRequest) -> bool:
    return request.param


class TestTheCardPromisesNothing:
    """Somebody has to act: the card must not say that the next sync does the rest."""

    @pytest.mark.parametrize(("path", "scope", "what"), [
        ("/2.0/users", "Manage users", "to list its users"),
        ("/2.0/events", "Manage enterprise properties", "to read its event stream"),
    ])
    async def test_a_missing_permission_names_what_to_turn_on(
        self, box_api, db, checkpoints, governor_clock, full, path, scope, what,
    ) -> None:
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.fail("GET", path, 403, times=1000, code=REFUSED)

        card = await sync(connector, checkpoints, db, full=full)

        assert card.outcome == "failed"
        assert card.says.startswith(
            f"{WORDS['permission']} Details: In the Box Developer Console, turn on the app's '{scope}' scope, then have a "
            f"Box admin re-authorize the app in the Box Admin Console. Box refused {what}, so ")
        box_api.faults.clear()
        governor_clock.now += 3600
        assert await sync(connector, checkpoints, db, full=False) == UP_TO_DATE

    async def test_a_429_beside_it_does_not_hide_a_missing_permission(self, box_api, db, checkpoints) -> None:
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.fail("GET", "/2.0/groups", 429, times=1000, headers={"Retry-After": "1"})
        box_api.fail("GET", "/2.0/events", 403, times=1000, code=REFUSED)

        card = await sync(connector, checkpoints, db, full=False)

        assert card.outcome == "failed" and card.says.startswith(f"{WORDS['permission']} Details: ")
        assert "'Manage enterprise properties' scope" in card.says

    async def test_an_app_that_may_read_no_file_or_folder(self, box_api, db, checkpoints, full) -> None:
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.items["file-1"]["name"] = "plan-2.pdf"
        box_api.add_event("RENAME", {"item_type": "file", "item_id": "file-1", "item_name": "plan-2.pdf"})
        box_api.refuse_content(REFUSED)

        card = await sync(connector, checkpoints, db, full=full)

        assert card.outcome == "failed"
        assert card.says.startswith(f"{WORDS['permission']} Details: Box refuses the app's reads of files and folders, so ")

    async def test_what_decides_the_headline_is_told_first(self, box_api, db, checkpoints) -> None:
        """The card keeps 300 characters, and the text about missing groups, which the run meets first, has more."""
        teams(box_api, db, groups=10)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.groups = {"t-0": box_api.groups["t-0"]}
        box_api.fail("GET", "/2.0/events", 403, times=1000, code=REFUSED)

        card = await sync(connector, checkpoints, db, full=False)

        assert card.says.startswith(
            f"{WORDS['permission']} Details: In the Box Developer Console, turn on the app's 'Manage enterprise properties' scope, ")

    async def test_a_refusal_of_the_whole_app_is_told_before_what_the_run_met_first(self, box_api, db, checkpoints) -> None:
        teams(box_api, db, groups=2)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.fail("GET", "/2.0/groups", 503, times=1000)
        box_api.refuse_content(REFUSED)

        card = await sync(connector, checkpoints, db, full=True)

        assert card.says.startswith(f"{WORDS['permission']} Details: Box refuses the app's reads of files and folders, so ")

    async def test_a_refused_sign_in_is_told_in_full(self, box_api, db, checkpoints, full) -> None:
        """Nothing of the text is taken for a stored secret and hidden."""
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.refuse_tokens = True
        box_api.valid_tokens.clear()

        card = await sync(connector, checkpoints, db, full=full)

        assert (card.outcome, card.says) == ("failed", (
            f"{WORDS['auth']} Details: Box refused this connector's sign-in, even with a new token. In the Box Admin Console, "
            "check that the app is still authorized and enabled, and that the connector's settings hold its current client "
            "ID and secret."))


class TestTheNextSyncReadsTheRest:
    """Here the promise is made, and it is kept."""

    @pytest.mark.parametrize(("reads", "full"), [(True, False), (True, True), (False, False)], ids=["read", "read, full", "save"])
    async def test_a_fault_of_pipeshub_s_own_store_is_not_blamed_on_box(self, box_api, db, checkpoints, full, reads) -> None:
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.items["file-1"]["name"] = "plan-2.pdf"
        box_api.add_event("RENAME", {"item_type": "file", "item_id": "file-1", "item_name": "plan-2.pdf"})
        refuse_the_marks(connector, reads=reads)

        card = await sync(connector, checkpoints, db, full=full)

        assert card.outcome == "partial"
        assert card.says.startswith(
            f"{WORDS['incomplete']} Details: PipesHub could not read or save its own list of the Box changes still to apply, so "
            "some changes made in Box may not be applied yet. The next sync tries again. If this keeps happening, check "
            "PipesHub's databases, then run a Full sync.")

    async def test_without_the_user_list(self, box_api, db, checkpoints, governor_clock) -> None:
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.fail("GET", "/2.0/users", 503, times=1000)

        card = await sync(connector, checkpoints, db, full=False)

        assert card == incomplete(
            "Box's user list could not be read in full, so no account was linked or removed and no change applied (HTTP 503). "
            "The next sync tries again.")
        box_api.faults.clear()
        governor_clock.now += 3600
        assert await sync(connector, checkpoints, db, full=False) == UP_TO_DATE

    @pytest.mark.parametrize("path", ["/2.0/groups", "/2.0/groups/t-1/memberships"], ids=["the list", "one group's members"])
    async def test_without_the_groups_no_change_is_applied(self, box_api, db, checkpoints, governor_clock, path) -> None:
        teams(box_api, db, groups=2)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.add_file("file-2", "new.pdf", ALICE)
        box_api.add_event("UPLOAD", {
            "item_type": "file", "item_id": "file-2", "item_name": "new.pdf", "owned_by": {"type": "user", "id": ALICE},
            "parent": {"type": "folder", "id": "0"}})
        box_api.fail("GET", path, 503, times=1000)

        card = await sync(connector, checkpoints, db, full=False)

        assert card == incomplete(
            "Box's group list could not be read, so group access in PipesHub was not updated (HTTP 503). The next sync tries "
            "again.")
        assert "file-2" not in db.readable(ALICE_EMAIL)
        box_api.faults.clear()
        governor_clock.now += 3600
        assert await sync(connector, checkpoints, db, full=False) == UP_TO_DATE
        assert "file-2" in db.readable(ALICE_EMAIL)

    async def test_a_folder_box_did_not_list(self, box_api, db, checkpoints, governor_clock) -> None:
        alice(box_api, db)
        box_api.add_folder("1001", "Plans", ALICE)
        box_api.add_file("2001", "a.txt", ALICE, parent="1001")
        connector = await ready_connector(db, checkpoints)
        box_api.fail("GET", "/2.0/folders/1001/items", 503, times=1000)

        card = await sync(connector, checkpoints, db, full=True)

        assert "2001" not in db.readable(ALICE_EMAIL)
        assert card == incomplete(
            "This full sync could not read all files and folders in the Box folder 1001, so some may be missing from search or "
            "out of date (HTTP 503). The next sync tries again.", owes_a_full_sync=True)
        box_api.faults.clear()
        governor_clock.now += 3600
        assert await sync(connector, checkpoints, db, full=False) == UP_TO_DATE
        assert "2001" in db.readable(ALICE_EMAIL)

    async def test_an_account_whose_files_box_did_not_list(self, box_api, db, checkpoints, governor_clock) -> None:
        """An hourly sync reads bob's files once more because alice shared one with him. It sends no notice for it."""
        alice(box_api, db)
        box_api.add_user(BOB, BOB_EMAIL, "Bob")
        db.active_emails.add(BOB_EMAIL)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.collaborate("file-1", BOB)
        box_api.add_event("COLLABORATION_ACCEPT", {
            "file_id": "file-1", "file_name": "plan.pdf", "user_id": BOB, "user_name": "Bob", "owned_by": {"type": "user", "id": ALICE},
        }, additional_details={"role": "Viewer"})
        box_api.fail("GET", "/2.0/folders/0/items", 503, times=1000, as_user=BOB)

        card = await sync(connector, checkpoints, db, full=False)

        assert card == incomplete(
            f"This sync could not read all files and folders of the Box user {BOB}, so some may be missing from search or out of date.")
        assert connector.run_state.problems == []
        box_api.faults.clear()
        governor_clock.now += 3600
        assert await sync(connector, checkpoints, db, full=False) == UP_TO_DATE

    async def test_an_event_stream_box_did_not_give(self, box_api, db, checkpoints, governor_clock) -> None:
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.fail("GET", "/2.0/events", 503, times=1000)

        card = await sync(connector, checkpoints, db, full=False)

        assert card == incomplete(
            "Box's event stream could not be read, so changes made in Box since the last sync were not applied (HTTP 503). The "
            "next sync tries again.")
        box_api.faults.clear()
        governor_clock.now += 3600
        assert await sync(connector, checkpoints, db, full=False) == UP_TO_DATE

    async def test_what_is_only_told_does_not_decide(self, box_api, db, checkpoints) -> None:
        """A missing permission without which the sync goes on is told, and does not fail it."""
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.fail("GET", "/2.0/groups", 403, times=1000, code=REFUSED)
        box_api.fail("GET", "/2.0/events", 503, times=1000)

        card = await sync(connector, checkpoints, db, full=False)

        assert card.outcome == "partial"
        assert card.says.startswith(f"{WORDS['incomplete']} Details: Box's event stream could not be read, so ")
        assert "turn on the app's 'Manage groups' scope" in card.says

    async def test_most_groups_missing_from_box_s_list(self, box_api, db, checkpoints) -> None:
        teams(box_api, db, groups=10)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.groups = {"t-0": box_api.groups["t-0"]}

        card = await sync(connector, checkpoints, db, full=False)

        assert card.outcome == "partial"
        assert card.says.startswith(
            f"{WORDS['incomplete']} Details: Box's group list no longer shows 9 of the 12 stored groups, so they keep their "
            "access for now. The next sync removes each one that is still missing if Box says it no longer exists.")
        assert await sync(connector, checkpoints, db, full=False) == UP_TO_DATE

    @pytest.mark.parametrize("noted", [False, True], ids=["nothing else", "a missing permission is told"])
    async def test_a_sync_box_held_back(self, box_api, db, checkpoints, governor_clock, noted) -> None:
        """Nobody has to do anything about a 429: the card says it, and no notice is sent for it."""
        alice(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.fail("GET", "/2.0/events", 429, times=1000, headers={"Retry-After": "1"})
        if noted:
            box_api.fail("GET", "/2.0/groups", 403, times=1000, code=REFUSED)

        card = await sync(connector, checkpoints, db, full=False)

        assert card.outcome == "partial"
        assert card.says.startswith(
            f"{WORDS['incomplete']} Details: Box's event stream could not be read, so changes made in Box since the last sync "
            "were not applied (HTTP 429). The next sync tries again.")
        assert ("'Manage groups' scope" in card.says) == noted
        assert not any("event stream" in line for line in connector.run_state.problems)
        box_api.faults.clear()
        governor_clock.now += 3600
        assert await sync(connector, checkpoints, db, full=False) == UP_TO_DATE

    async def test_a_full_sync_that_did_not_cover_everybody_runs_once_more(self, box_api, db, checkpoints) -> None:
        """Somebody left whose content Box keeps, and nobody else sees the folder a shared file is in. The full sync ends as
        partial, and the platform owes a second one."""
        staff(box_api, db)
        box_api.add_folder("1001", "Private", ALICE)
        box_api.add_file("2001", "a.txt", ALICE, parent="1001")
        box_api.collaborate("2001", BOB)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        box_api.set_status(ALICE, "inactive", keep_available=True)

        card = await sync(connector, checkpoints, db, full=True)

        assert card == incomplete("Box did not show which folder some items are in now.", owes_a_full_sync=True)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        assert "2001" in db.readable(BOB_EMAIL)

    async def test_items_that_wait_for_a_full_sync_are_told_until_somebody_starts_it(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        monkeypatch.setattr(box_events, "OWNER_WALK_CALLS_PER_RUN", 6)
        monkeypatch.setattr(box_connector, "OWNER_WALK_CALLS_PER_RUN", 6)
        staff(box_api, db)
        connector = await ready_connector(db, checkpoints)
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
        for n in range(20):
            box_api.add_file(f"w-{n:02}", f"w{n:02}.pdf", ALICE)
            box_api.collaborate(f"w-{n:02}", BOB)
        owe(checkpoints, owner_walk(ALICE, "w-19", "w-18"))

        cards = [await sync(connector, checkpoints, db, full=False) for _ in range(3)]

        assert cards == [incomplete(
            "2 new or changed Box item(s) wait for a manual Full sync: reading their owner's files again reached a sync's "
            "limit of 6 Box calls.")] * 3
        assert await sync(connector, checkpoints, db, full=True) == UP_TO_DATE
