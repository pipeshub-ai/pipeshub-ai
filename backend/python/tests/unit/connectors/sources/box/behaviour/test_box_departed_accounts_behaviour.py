"""Box accounts that cannot sign in, an inactive owner's hidden content, and honest coverage.

Driven over the fake Box API with the real Box SDK underneath, like the other behaviour tests. What a PipesHub user
reads is the fake database's model of the graph's access query (``FakeBoxRecordsDb.readable``): only a linked user
passes the connector's gate, and a record is read through a grant on it or on what it inherits from.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    ROOT_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)
from test_box_account_worlds import replacing_writes

from app.config.constants.arangodb import AppStatus
from app.connectors.core.base.connector.failure_notices import INCOMPLETE
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

ALICE, BOB, CAROL, DAN = "u-alice", "u-bob", "u-carol", "u-dan"
EMAIL = {ALICE: "alice@acme.test", BOB: "bob@acme.test", CAROL: "carol@acme.test", DAN: "dan@acme.test"}


def enterprise(api: FakeBoxApi, db: FakeBoxRecordsDb, *user_ids: str) -> None:
    """Box accounts that are also active PipesHub users, listed in this order."""
    for user_id in user_ids:
        api.add_user(user_id, EMAIL[user_id], user_id.removeprefix("u-").title())
        db.active_emails.add(EMAIL[user_id])


def item_event(item_id: str, name: str, owner: str) -> dict[str, Any]:
    return {"item_type": "file", "item_id": item_id, "item_name": name, "owned_by": {"type": "user", "id": owner}}


def as_user(api: FakeBoxApi, user_id: str) -> list[Any]:
    return [r for r in api.requests if r.as_user == user_id]


def runner_graph() -> AsyncMock:
    """The graph provider ``run_sync_task`` writes the app's status to; its unlink strips what a full sync missed."""
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"id": CONNECTOR_ID, "status": AppStatus.FULL_SYNCING.value})
    graph.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(0, True))
    return graph


async def platform_full_sync(connector: BoxConnector, checkpoints: FakeCheckpointStore) -> AsyncMock:
    """A full sync as the platform runs one: sync points deleted first, then ``run_sync_task`` and its unlink."""
    checkpoints.sync_points.clear()
    graph = runner_graph()
    await run_sync_task(
        connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"), start_status=AppStatus.FULL_SYNCING.value
    )
    return graph


async def platform_full_sync_unlinking(
    connector: BoxConnector, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb,
) -> tuple[AsyncMock, list[str]]:
    """``platform_full_sync`` whose unlink really strips the records the run did not see, as the graph's removes their edges."""
    checkpoints.sync_points.clear()
    unlinked: list[str] = []

    async def unlink(connector_id: str, by_collection: dict[str, set[str]], **_: object) -> tuple[int, bool]:
        seen = by_collection.get("records", set())
        for external_id in [e for e, r in db.records.items() if r.id not in seen]:
            db.records.pop(external_id)
            db.permissions.pop(external_id, None)
            unlinked.append(external_id)
        return len(unlinked), True

    graph = runner_graph()
    graph.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=unlink)
    await run_sync_task(
        connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"), start_status=AppStatus.FULL_SYNCING.value
    )
    return graph, unlinked


SIGN_IN = {"active", "cannot_delete_edit", "cannot_delete_edit_upload"}


def mail(user_id: str) -> str:
    return EMAIL.get(user_id) or f"{user_id}@acme.test"


def add(api: FakeBoxApi, db: FakeBoxRecordsDb, user_id: str, status: str = "active", keep: bool = False,
        pipeshub: bool = True) -> None:
    """A Box account; ``pipeshub`` makes it an active PipesHub user too (a full sync walks only those)."""
    api.add_user(user_id, mail(user_id), user_id.removeprefix("u-").title(), status=status, keep_available=keep)
    if pipeshub:
        db.active_emails.add(mail(user_id))


def box_reads(api: FakeBoxApi, user_id: str) -> set[str]:
    """What Box lets this account read: nothing once it cannot sign in or is gone; otherwise its own items and every item
    under a collaboration that reaches it, directly or through a group it is in, except an inactive owner's content that
    is not kept available."""
    user = api.users.get(user_id)
    if user is None or user["status"] not in SIGN_IN:
        return set()
    groups = {g for g, members in api.memberships.items() if user_id in members}

    def reaches(node_id: str) -> bool:
        return any(
            c["accessible_by"]["id"] == user_id or (c["accessible_by"]["type"] == "group" and c["accessible_by"]["id"] in groups)
            for c in api.collaborations.get(node_id, [])
        )

    def visible(item_id: str) -> bool:
        item = api.items[item_id]
        if item["owner"] != user_id and api._hidden(item):
            return False
        node = item
        while node is not None:
            if node["owner"] == user_id or reaches(node["id"]):
                return True
            node = api.items.get(node["parent"])
        return False

    return {item_id for item_id in api.items if visible(item_id)}


def over_shares(api: FakeBoxApi, db: FakeBoxRecordsDb, user_ids: list[str]) -> dict[str, set[str]]:
    return {u: extra for u in user_ids if (extra := db.readable(mail(u)) - box_reads(api, u))}


def under_shares(api: FakeBoxApi, db: FakeBoxRecordsDb, user_ids: list[str]) -> dict[str, set[str]]:
    return {u: missing for u in user_ids if (missing := box_reads(api, u) - db.readable(mail(u)))}


def rewrite_users(api: FakeBoxApi, monkeypatch: pytest.MonkeyPatch, change: Any) -> None:  # noqa: ANN401
    """Rewrite each GET /users page the fake answers: ``change(query, payload)`` edits it in place."""
    original = api._users

    def users(request: Any, q: dict[str, str]) -> Any:  # noqa: ANN401
        response = original(request, q)
        payload = json.loads(response._content)
        change(q, payload)
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(api, "_users", users)


MARKER = f"/services/connectors/{CONNECTOR_ID}/box_owner_edges_complete"
HOLD_TOLD = f"/services/connectors/{CONNECTOR_ID}/box_withdrawal_hold_told"
# All a new connector's first full sync keeps in KV: it read the whole sharing history, so it owes no second read of it.
CAUGHT_UP = {f"/services/connectors/{CONNECTOR_ID}/box/share_history_catch_up": {"state": "done"}}


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform's one retry of an incomplete full sync is module state: each test starts owing none."""
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


def share_with_everyone(api: FakeBoxApi, item_id: str) -> None:
    """Shares an item with every account in the enterprise, as a group collaboration (the group g-everyone holds every
    account that exists now). A shared link, even a company one, grants no one in PipesHub; a collaboration does."""
    if "g-everyone" not in api.groups:
        api.add_group("g-everyone", "Everyone")
    api.memberships["g-everyone"] = list(api.users)
    api.collaborate(item_id, "g-everyone", kind="group")


def box_reads_with_links(api: FakeBoxApi, user_id: str) -> set[str]:
    """``box_reads``, shared links included. A company link on an item or on a folder above it grants no one in PipesHub:
    in Box it opens the item only for company members who hold the link, and Box does not list it in their files or
    search, so what an account reads comes from its own items and the collaborations that reach it alone."""
    return box_reads(api, user_id)


def over_with_links(api: FakeBoxApi, db: FakeBoxRecordsDb, user_ids: list[str]) -> dict[str, set[str]]:
    """What an active PipesHub user reads in PipesHub and not in Box, shared links included."""
    return {u: x for u in user_ids if mail(u) in db.active_emails and (x := db.readable(mail(u)) - box_reads_with_links(api, u))}


async def run_kind(kind: str, connector: BoxConnector, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb) -> None:
    """The next run as an incremental run, a connector full sync (no saved position) or a platform full run."""
    if kind == "incremental":
        await connector.run_sync()
    elif kind == "connector full":
        checkpoints.sync_points.clear()
        await connector.run_sync()
    else:
        await platform_full_sync_unlinking(connector, checkpoints, db)


def written_since(db: FakeBoxRecordsDb, mark: int) -> set[str]:
    return {r.external_record_id for batch in db.record_batches[mark:] for r in batch}


def count_asks(checkpoints: FakeCheckpointStore) -> list[str]:
    """Every pendingFullSync the connector writes on its app node, in order."""
    asked: list[str] = []
    original = checkpoints.graph_provider.update_node

    async def update_node(key: str, collection: str, updates: dict[str, Any]) -> bool:
        if updates.get(ConnectorStateKeys.PENDING_FULL_SYNC) is True:
            asked.append(key)
        return await original(key, collection, updates)

    checkpoints.graph_provider.update_node = update_node
    return asked


def drive_grant(db: FakeBoxRecordsDb, user_id: str) -> bool:
    return any(p.entity_type.value == "USER" and p.type.value == "OWNER" and (p.email or "").lower() == mail(user_id)
               for p in db.record_group_permissions.get(user_id, []))


def deactivate_on(api: FakeBoxApi, monkeypatch: pytest.MonkeyPatch, user_id: str, path: str) -> None:
    """The account is deactivated (not kept available) just before Box answers this request As-User it."""
    original = api.send

    def send(request: Any, **kw: Any) -> Any:  # noqa: ANN401
        if request.headers.get("As-User") == user_id and request.url.split("?")[0].endswith(path):
            api.users[user_id]["status"] = "inactive"
            api.users[user_id]["is_collaborated_content_available_when_owner_inactive"] = False
        return original(request, **kw)

    monkeypatch.setattr(api, "send", send)


class TestWhoIsLinked:
    async def test_only_accounts_that_can_sign_in_are_linked(self, box_api, db, checkpoints) -> None:
        box_api.add_user(ALICE, EMAIL[ALICE], status="active")
        box_api.add_user(BOB, EMAIL[BOB], status="cannot_delete_edit")
        box_api.add_user(CAROL, EMAIL[CAROL], status="cannot_delete_edit_upload")
        box_api.add_user(DAN, EMAIL[DAN], status="inactive")
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        assert set(db.app_users) == {EMAIL[ALICE], EMAIL[BOB], EMAIL[CAROL]}

    @pytest.mark.parametrize("leaves", ["deactivated", "deleted"])
    async def test_departed_account_is_withdrawn_after_complete_list(self, box_api, db, checkpoints, leaves) -> None:
        enterprise(box_api, db, ALICE, CAROL)
        box_api.add_folder("fold-d", "Docs", ALICE)
        box_api.add_file("file-d", "plan.txt", ALICE, parent="fold-d")
        box_api.collaborate("fold-d", CAROL)
        box_api.add_file("file-c", "mine.txt", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(EMAIL[CAROL]) == {"fold-d", "file-d", "file-c"}
        if leaves == "deactivated":
            box_api.set_status(CAROL, "inactive")
        else:
            box_api.delete_user(CAROL)

        await connector.run_sync()

        assert db.withdrawn == [(EMAIL[CAROL], True)]
        assert db.readable(EMAIL[CAROL]) == set()
        assert EMAIL[CAROL] not in db.access("fold-d")
        assert db.readable(EMAIL[ALICE]) == {"fold-d", "file-d"}

    async def test_incomplete_user_list_changes_nobody(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db, CAROL, ALICE, BOB)
        box_api.max_page = 2
        box_api.add_folder("fold-d", "Docs", ALICE)
        box_api.collaborate("fold-d", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        before = db.readable(EMAIL[CAROL])
        assert "fold-d" in before
        # Both on the first page, which is read; the second page answers 503 to every try.
        box_api.set_status(CAROL, "inactive")
        enterprise(box_api, db, DAN)
        box_api.users = {k: box_api.users[k] for k in (CAROL, DAN, ALICE, BOB)}
        box_api.fail("GET", "/2.0/users", 503, times=5, query={"marker": "2"})

        await connector.run_sync()

        assert db.withdrawn == []
        assert EMAIL[DAN] not in db.app_users
        assert db.readable(EMAIL[CAROL]) == before

    async def test_returning_account_reads_again(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db, ALICE, CAROL)
        box_api.add_group("g-eng", "Engineering", (CAROL,))
        box_api.add_folder("fold-d", "Docs", ALICE)
        box_api.add_file("file-d", "plan.txt", ALICE, parent="fold-d")
        box_api.collaborate("fold-d", CAROL)
        box_api.add_folder("fold-g", "Team", ALICE)
        box_api.collaborate("fold-g", "g-eng", kind="group")
        box_api.add_file("file-c", "mine.txt", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        reads = db.readable(EMAIL[CAROL])
        assert reads == {"fold-d", "file-d", "fold-g", "file-c"}
        box_api.set_status(CAROL, "inactive")
        await connector.run_sync()
        assert db.readable(EMAIL[CAROL]) == set()
        assert db.record_group_permissions[CAROL] == []

        box_api.set_status(CAROL, "active")
        before = len(box_api.requests)
        await connector.run_sync()

        this_run = box_api.requests[before:]
        assert [r for r in this_run if r.as_user == ALICE] == []          # an incremental run: no one else is walked
        assert any(r.path == f"/2.0/folders/{ROOT_ID}/items" and r.as_user == CAROL for r in this_run)
        assert [p.email for p in db.record_group_permissions[CAROL]] == [EMAIL[CAROL]]
        assert db.readable(EMAIL[CAROL]) == reads

    async def test_new_account_is_walked_in_the_run_that_links_it(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db, ALICE)
        box_api.add_folder("fold-d", "Docs", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        enterprise(box_api, db, DAN)
        box_api.collaborate("fold-d", DAN)
        box_api.add_file("file-n", "first.txt", DAN)

        await connector.run_sync()

        assert checkpoints.cursor()["cursor"] == box_api.stream_head
        assert [p.email for p in db.record_group_permissions[DAN]] == [EMAIL[DAN]]
        assert db.readable(EMAIL[DAN]) == {"fold-d", "file-n"}

    async def test_returning_accounts_only_access_is_a_file_shared_with_it(self, box_api, db, checkpoints) -> None:
        # Box lists a file shared with an account at that account's root, inside a folder it cannot open.
        everyone = [ALICE, CAROL]
        for user_id in everyone:
            add(box_api, db, user_id)
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.add_file("file-s", "q3.txt", ALICE, parent="fold-a")
        box_api.collaborate("file-s", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(EMAIL[CAROL]) == {"file-s"}
        box_api.set_status(CAROL, "inactive")
        await connector.run_sync()
        assert db.readable(EMAIL[CAROL]) == set()

        box_api.set_status(CAROL, "active")
        await connector.run_sync()

        assert db.readable(EMAIL[CAROL]) == {"file-s"}
        assert over_shares(box_api, db, everyone) == {}

    @pytest.mark.parametrize("kind", ["incremental", "connector full", "platform full"])
    async def test_returning_owner_with_no_pipeshub_account_gives_its_collaborators_back_their_access(
        self, box_api, db, checkpoints, kind,
    ) -> None:
        everyone = [ALICE, "u-zed"]
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed", pipeshub=False)                       # a Box account only: a full sync never walks it
        box_api.add_folder("fold-z", "Zed's", "u-zed")
        box_api.add_file("file-z", "z.txt", "u-zed", parent="fold-z")
        box_api.add_file("file-zp", "private.txt", "u-zed")              # shared with no one
        box_api.collaborate("fold-z", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == {"fold-z", "file-z"}
        box_api.set_status("u-zed", "inactive")                          # not kept available: Box hides fold-z from alice
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == set()

        box_api.set_status("u-zed", "active")
        if kind == "incremental":
            await connector.run_sync()
        elif kind == "connector full":
            checkpoints.sync_points.clear()
            await connector.run_sync()
        else:
            await platform_full_sync_unlinking(connector, checkpoints, db)   # file-z is kept, not unlinked: it comes back with its folder

        assert over_shares(box_api, db, everyone) == {}
        assert db.readable(EMAIL[ALICE]) == {"fold-z", "file-z"}
        assert "file-zp" not in db.records                               # its root is not walked: nothing no one reads
        assert as_user(box_api, "u-zed") and not [r for r in as_user(box_api, "u-zed") if r.path.endswith("/items")]

    async def test_an_account_holding_its_drive_through_one_of_two_links_is_not_restored_again(self, box_api, db, checkpoints) -> None:
        # A login change leaves a second user with the same Box id linked; the account still holds its drive.
        add(box_api, db, ALICE)
        box_api.add_file("file-a", "a.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        stale = db.app_users[EMAIL[ALICE]].model_copy(update={"id": "old-node", "email": "alice.old@acme.test"})
        db.app_users["alice.old@acme.test"] = stale
        db.user_ids["alice.old@acme.test"] = "old-node"
        before = len(box_api.requests)

        await connector.run_sync()

        assert [r for r in box_api.requests[before:] if r.as_user == ALICE] == []
        assert db.readable(EMAIL[ALICE]) == {"file-a"}

    @pytest.mark.parametrize("cut", ["drive read", "root listing", "own folder", "shared folder", "group write", "drive grant write"])
    async def test_a_restore_cut_short_anywhere_is_repeated_once_and_then_stops(self, box_api, db, checkpoints, cut) -> None:
        everyone = [ALICE, CAROL]
        for user_id in everyone:
            add(box_api, db, user_id)
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.add_file("file-a", "q3.txt", ALICE, parent="fold-a")
        box_api.collaborate("fold-a", CAROL)
        box_api.add_folder("fold-c", "Mine", CAROL)
        box_api.add_file("file-c", "mine.txt", CAROL, parent="fold-c")
        box_api.add_file("file-d", "direct.txt", ALICE)
        box_api.collaborate("file-d", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(EMAIL[CAROL]) == {"fold-a", "file-a", "fold-c", "file-c", "file-d"}
        box_api.set_status(CAROL, "inactive")
        await connector.run_sync()
        box_api.set_status(CAROL, "active")
        original_groups = db.on_new_record_groups
        if cut == "drive read":
            box_api.fail("GET", f"/2.0/folders/{ROOT_ID}", 503, times=100, as_user=CAROL)
        elif cut == "root listing":
            box_api.fail("GET", f"/2.0/folders/{ROOT_ID}/items", 503, times=100, as_user=CAROL)
        elif cut == "own folder":
            box_api.fail("GET", "/2.0/folders/fold-c/items", 503, times=100, as_user=CAROL)
        elif cut == "shared folder":
            box_api.fail("GET", "/2.0/folders/fold-a/items", 503, times=100, as_user=CAROL)
        elif cut == "group write":
            db.failing.add("on_new_record_groups")
        else:
            async def fail_the_grant(groups: list[tuple[Any, list[Any] | None]]) -> None:
                if any(perms for _, perms in groups):
                    raise RuntimeError("database unavailable (drive grant)")
                await original_groups(groups)
            db.on_new_record_groups = fail_the_grant

        await connector.run_sync()                                       # the restore is cut short

        assert not drive_grant(db, CAROL)
        assert over_shares(box_api, db, everyone) == {}
        box_api.faults.clear()
        db.failing.discard("on_new_record_groups")
        db.on_new_record_groups = original_groups
        await connector.run_sync()                                       # restored in full by the next run
        assert drive_grant(db, CAROL)
        assert over_shares(box_api, db, everyone) == {} and under_shares(box_api, db, everyone) == {}
        before = len(box_api.requests)
        await connector.run_sync()                                       # and not again
        assert [r.path for r in box_api.requests[before:] if r.as_user == CAROL and r.path.startswith("/2.0/folders")] == []

    async def test_a_returning_account_outside_pipeshub_writes_again_only_what_someone_in_pipeshub_reads(
        self, box_api, db, checkpoints,
    ) -> None:
        # zed was a PipesHub user, so its private file is stored; then it leaves PipesHub, leaves Box, and comes back.
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        box_api.add_folder("fold-z", "Zed's", "u-zed")
        box_api.add_file("file-z", "shared.txt", "u-zed", parent="fold-z")
        box_api.collaborate("fold-z", ALICE)
        box_api.add_file("file-zp", "private.txt", "u-zed")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"file-zp", "file-z", "fold-z"} <= set(db.records)
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        box_api.set_status("u-zed", "active")
        batches = len(db.record_batches)

        await connector.run_sync()

        written = {r.external_record_id for batch in db.record_batches[batches:] for r in batch}
        assert {"fold-z", "file-z"} <= db.readable(EMAIL[ALICE])
        assert written == {"fold-z", "file-z"}, "what alice reads, by its own grant or through its folder, is written again; the private file is not"

    async def test_unlicensed_a_returning_accounts_directly_shared_file_still_gets_its_content(
        self, box_api, db, checkpoints,
    ) -> None:
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        box_api.add_file("file-z", "shared.txt", "u-zed")
        box_api.collaborate("file-z", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        box_api.set_status("u-zed", "active")
        db.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed
        batches = len(db.record_batches)

        await connector.run_sync()

        # No collaborator is read, so "nobody in PipesHub reads it" is unknown, not true: written, grants kept.
        written = {r.external_record_id for batch in db.record_batches[batches:] for r in batch}
        assert "file-z" in written

    @pytest.mark.parametrize("kind", ["incremental", "connector full", "platform full"])
    async def test_a_returning_owner_outside_pipeshub_gets_what_it_shared_with_everyone_back(self, box_api, db, checkpoints, kind) -> None:
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        box_api.add_file("file-co", "handbook.pdf", "u-zed")
        share_with_everyone(box_api, "file-co")
        box_api.add_folder("fold-co", "Policies", "u-zed")
        share_with_everyone(box_api, "fold-co")
        box_api.add_file("file-in", "leave.pdf", "u-zed", parent="fold-co")   # reached only through its folder's link
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()                                       # zed's own walk writes them while zed is a PipesHub user
        assert {"file-co", "fold-co", "file-in"} <= db.readable(EMAIL[ALICE])
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")                          # not kept available: hidden from everyone else
        await connector.run_sync()
        assert not {"file-co", "fold-co", "file-in"} & db.readable(EMAIL[ALICE])
        box_api.set_status("u-zed", "active")                            # back: the share with everyone works again in Box

        if kind == "incremental":
            await connector.run_sync()
        elif kind == "connector full":
            checkpoints.sync_points.clear()
            await connector.run_sync()
        else:
            await platform_full_sync_unlinking(connector, checkpoints, db)
        await connector.run_sync()

        # Everyone in the enterprise reads them again in Box; the file comes back with its folder, kept as stored.
        assert {"file-co", "fold-co", "file-in"} <= db.readable(EMAIL[ALICE]), kind

    async def test_a_failed_read_of_pipeshub_users_restores_nobody_until_the_next_run(self, box_api, db, checkpoints) -> None:
        for user_id in (ALICE, CAROL):
            add(box_api, db, user_id)
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.collaborate("fold-a", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status(CAROL, "inactive")
        await connector.run_sync()
        box_api.set_status(CAROL, "active")
        db.fail_active_users = True

        await connector.run_sync()                                       # the run goes on to the events

        assert db.readable(EMAIL[CAROL]) == set()
        assert checkpoints.cursor()["cursor"] == box_api.stream_head
        db.fail_active_users = False
        await connector.run_sync()
        assert db.readable(EMAIL[CAROL]) == {"fold-a"}

    async def test_restore_cut_short_is_repeated_by_the_next_run(self, box_api, db, checkpoints) -> None:
        everyone = [ALICE, CAROL]
        for user_id in everyone:
            add(box_api, db, user_id)
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.add_file("file-a", "q3.txt", ALICE, parent="fold-a")
        box_api.collaborate("fold-a", CAROL)
        box_api.add_file("file-c", "mine.txt", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(EMAIL[CAROL]) == {"fold-a", "file-a", "file-c"}
        box_api.set_status(CAROL, "inactive")
        await connector.run_sync()
        assert db.readable(EMAIL[CAROL]) == set()

        box_api.set_status(CAROL, "active")
        box_api.fail("GET", f"/2.0/folders/{ROOT_ID}/items", 503, times=100, as_user=CAROL)
        await connector.run_sync()                                       # the restore is cut short
        assert over_shares(box_api, db, everyone) == {}
        assert db.record_group_permissions[CAROL] == []                  # so her own grant waits for a complete read
        box_api.faults.clear()
        await connector.run_sync()                                       # the next incremental run, nothing failing

        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}
        assert [p.email for p in db.record_group_permissions[CAROL]] == [EMAIL[CAROL]]


class TestTheUsersRead:
    """The read of the PipesHub users decides whom a full sync walks and who reads what a returning account holds. On
    Neo4j and ArangoDB a failed read answers an empty list unless asked to raise, so it is always asked to: an empty
    list would read as nobody to walk and nobody reading anything."""

    @pytest.mark.parametrize("returning", ["pipeshub user", "outside pipeshub"])
    async def test_a_users_read_that_fails_in_a_restore_takes_no_readers_grant(self, box_api, db, checkpoints, returning) -> None:
        """carol, kept available while inactive, comes back; the restore's read of the PipesHub users fails. Nobody in
        PipesHub lost access in Box, so nobody may lose it here, in that run or later."""
        add(box_api, db, ALICE)
        add(box_api, db, BOB)
        add(box_api, db, CAROL, pipeshub=returning == "pipeshub user")
        box_api.add_folder("fold-team", "Team", CAROL)
        box_api.collaborate("fold-team", BOB)
        box_api.add_file("file-plan", "plan.txt", CAROL, parent="fold-team")
        box_api.add_file("file-direct", "direct.txt", CAROL)
        box_api.collaborate("file-direct", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-team", "file-plan"} <= db.readable(EMAIL[BOB]) and "file-direct" in db.readable(EMAIL[ALICE])
        box_api.set_status(CAROL, "inactive", keep_available=True)
        await connector.run_sync()
        box_api.set_status(CAROL, "active")
        db.fail_active_users = True

        await connector.run_sync()                                       # the restore; the users read fails

        assert not drive_grant(db, CAROL)                                # restored by a later run
        db.fail_active_users = False
        for _ in range(2):
            await connector.run_sync()
        assert under_shares(box_api, db, [ALICE, BOB]) == {}
        assert over_shares(box_api, db, [ALICE, BOB, CAROL]) == {}
        assert drive_grant(db, CAROL)

    async def test_a_platform_full_run_whose_users_read_fails_unlinks_nothing(self, box_api, db, checkpoints) -> None:
        """Honest coverage: a full sync that cannot tell whom to walk fails, so the platform unlinks nothing."""
        add(box_api, db, ALICE)
        add(box_api, db, BOB)
        box_api.add_folder("fold-a", "A", ALICE)
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-a")
        box_api.collaborate("fold-a", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        stored = set(db.records)
        db.fail_active_users = True

        with pytest.raises(RuntimeError):
            await platform_full_sync_unlinking(connector, checkpoints, db)

        assert set(db.records) == stored
        assert {"fold-a", "file-a"} <= db.readable(EMAIL[BOB])

    @pytest.mark.parametrize("kind", ["incremental", "connector full", "platform full"])
    async def test_a_pipeshub_user_inactive_in_pipeshub_during_a_reread_reads_the_record_again_once_active(
        self, box_api, db, checkpoints, kind,
    ) -> None:
        """bob's PipesHub account is inactive while zed's return is read, and bob stays linked (his Box account is active).
        Box never took bob's share away, so bob reads it again as soon as he is active in PipesHub."""
        add(box_api, db, ALICE)
        add(box_api, db, BOB)
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_file("file-zb", "for-bob.txt", "u-zed")
        box_api.collaborate("file-zb", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-zb" in db.readable(EMAIL[BOB])
        db.active_emails.discard(EMAIL[BOB])                             # inactive in PipesHub, still linked
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.set_status("u-zed", "active")
        await run_kind(kind, connector, checkpoints, db)                 # zed's return reads file-zb again
        db.active_emails.add(EMAIL[BOB])

        await connector.run_sync()

        assert "file-zb" in db.readable(EMAIL[BOB]), kind


class TestTheReread:
    """A returning account outside PipesHub, read again as it: what a reader in PipesHub reads in Box is written, by its
    own grants or through a folder written with it; whatever else it read keeps no grant, and nothing it did not read is
    kept past a full sync's unlink."""

    @staticmethod
    def zed_world(box_api: FakeBoxApi, db: FakeBoxRecordsDb) -> list[str]:
        """zed is a PipesHub user at first, so its own walk stores private, shared, group and everyone-shared content."""
        for user_id in (ALICE, BOB, "u-zed"):
            add(box_api, db, user_id)
        box_api.add_group("g-sales", "Sales", (BOB,))
        box_api.add_folder("fold-z", "Zed's", "u-zed")
        box_api.add_file("file-zin", "inside.txt", "u-zed", parent="fold-z")
        box_api.collaborate("fold-z", ALICE)
        box_api.add_file("file-zs", "shared.txt", "u-zed")
        box_api.collaborate("file-zs", ALICE)
        box_api.add_file("file-zg", "sales.txt", "u-zed")
        box_api.collaborate("file-zg", "g-sales", kind="group")
        box_api.add_file("file-zc", "handbook.pdf", "u-zed")
        share_with_everyone(box_api, "file-zc")
        box_api.add_file("file-zp", "private.txt", "u-zed")
        return [ALICE, BOB]

    @pytest.mark.parametrize("kind", ["incremental", "connector full", "platform full"])
    async def test_groups_everyone_shares_and_a_mix_of_private_and_shared_records(self, box_api, db, checkpoints, kind) -> None:
        everyone = self.zed_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"file-zg", "file-zc"} <= db.readable(EMAIL[BOB]) and "file-zp" in db.records
        db.active_emails.discard(mail("u-zed"))                          # zed leaves PipesHub
        box_api.set_status("u-zed", "inactive")                          # not kept available: hidden
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == set() and db.readable(EMAIL[BOB]) == set()
        box_api.set_status("u-zed", "active")
        mark = len(db.record_batches)

        await run_kind(kind, connector, checkpoints, db)
        await connector.run_sync()

        assert "file-zp" not in written_since(db, mark), "zed's private file is never written again"
        assert {"file-zg", "file-zc"} <= written_since(db, mark)        # a group's grant and the share with everyone are readers
        assert {u: x for u in everyone if (x := db.readable(mail(u)) - box_reads_with_links(box_api, u))} == {}
        assert {u: x for u in everyone if (x := box_reads_with_links(box_api, u) - db.readable(mail(u)))} == {}

    @pytest.mark.parametrize("kind", ["incremental", "connector full", "platform full"])
    async def test_what_a_folder_read_in_pipeshub_holds_comes_back_however_deep(self, box_api, db, checkpoints, kind) -> None:
        """A share of a folder with everyone reaches everything under it, folders inside folders included, and none of those names a
        reader of its own: each is written with the folder, listed in any order."""
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        box_api.add_folder("fold-co", "Policies", "u-zed")
        share_with_everyone(box_api, "fold-co")
        box_api.add_folder("fold-mid", "Leave", "u-zed", parent="fold-co")
        box_api.add_folder("fold-deep", "Deepest", "u-zed", parent="fold-mid")
        box_api.add_file("file-deep", "parental.pdf", "u-zed", parent="fold-deep")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        reads = {"fold-co", "fold-mid", "fold-deep", "file-deep"}
        assert reads <= db.readable(EMAIL[ALICE])
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        assert not reads & db.readable(EMAIL[ALICE])
        box_api.set_status("u-zed", "active")
        db.records = dict(sorted(db.records.items(), key=lambda kv: kv[0] != "fold-deep"))    # read again deepest first

        await run_kind(kind, connector, checkpoints, db)
        await connector.run_sync()

        assert reads <= db.readable(EMAIL[ALICE]), kind

    async def test_a_reader_whose_box_login_differs_in_case_from_its_pipeshub_address_is_a_reader(self, box_api, db, checkpoints) -> None:
        box_api.add_user(ALICE, "Alice@Acme.Test", "Alice")
        db.active_emails.add(EMAIL[ALICE])
        add(box_api, db, "u-zed")
        box_api.add_file("file-zs", "shared.txt", "u-zed")
        box_api.collaborate("file-zs", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == {"file-zs"}
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == set()
        box_api.set_status("u-zed", "active")

        await connector.run_sync()

        assert db.readable(EMAIL[ALICE]) == {"file-zs"}

    @pytest.mark.parametrize("kind", ["incremental", "connector full", "platform full"])
    async def test_a_share_box_removed_unheard_while_its_owner_was_away_is_not_read_after_the_return(
        self, box_api, db, checkpoints, kind,
    ) -> None:
        """zed, outside PipesHub, is deactivated with its content kept available, so nothing is hidden. While it is away,
        bob's share of the file is removed and no event says so. Read again on its return, the file names no reader in
        PipesHub, so bob's stored grant goes, and a platform full run does not keep the file past its unlink."""
        for user_id in (ALICE, BOB):
            add(box_api, db, user_id)
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_file("file-zs", "shared.txt", "u-zed")
        box_api.collaborate("file-zs", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-zs" in db.readable(EMAIL[BOB])
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        assert "file-zs" in db.readable(EMAIL[BOB])                    # kept available: as in Box
        box_api.collaborations["file-zs"] = []
        box_api.set_status("u-zed", "active")

        await run_kind(kind, connector, checkpoints, db)

        assert over_shares(box_api, db, [ALICE, BOB]) == {}
        if kind == "platform full":
            assert "file-zs" not in db.records                          # as without the read: no walk sees it

    async def test_a_group_share_removed_in_box_does_not_survive_the_platform_unlink(self, box_api, db, checkpoints) -> None:
        """The same through a real event: zed's file was shared with the Sales group; Box removes that share and the event
        reaches the connector, which cannot take a group's grant off from an event. The platform full run that sees zed
        come back reads the file again: its grants name no reader, so the group's grant goes with it."""
        for user_id in (ALICE, BOB, "u-zed"):
            add(box_api, db, user_id)
        box_api.add_group("g-sales", "Sales", (BOB,))
        box_api.add_file("file-zg", "sales.txt", "u-zed")
        collab = box_api.collaborate("file-zg", "g-sales", kind="group")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()                                       # zed's own walk stores it with the group's grant
        assert "file-zg" in db.readable(EMAIL[BOB])
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        assert "file-zg" in db.readable(EMAIL[BOB])
        box_api.collaborations["file-zg"] = []
        box_api.add_event("COLLABORATION_REMOVE", {
            "type": "collaboration", "id": collab, "item": {"type": "file", "id": "file-zg"},
            "accessible_by": {"type": "group", "id": "g-sales", "name": "Sales"},
        })
        for _ in range(4):                                               # past any hold of the batch
            await connector.run_sync()
        box_api.set_status("u-zed", "active")

        await platform_full_sync_unlinking(connector, checkpoints, db)

        assert over_shares(box_api, db, [ALICE, BOB]) == {}

    async def test_a_file_moved_out_of_a_shared_folder_while_its_owner_was_away_is_not_kept_under_it(self, box_api, db, checkpoints) -> None:
        """While zed (outside PipesHub, kept available) is away its file is moved from the folder bob reads into a private
        one, and no event says so. Read again on its return, the file names no reader and its folder is not one written
        here, so it is not kept: kept as stored it would still sit under bob's folder and inherit bob's grant."""
        for user_id in (ALICE, BOB):
            add(box_api, db, user_id)
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", BOB)
        box_api.add_folder("fold-own", "Mine", "u-zed")
        box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(EMAIL[BOB]) == {"fold-team", "file-plan"}
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items["file-plan"]["parent"] = "fold-own"
        box_api.set_status("u-zed", "active")

        await platform_full_sync_unlinking(connector, checkpoints, db)

        assert db.readable(EMAIL[BOB]) == {"fold-team"}
        assert over_shares(box_api, db, [ALICE, BOB]) == {}

    async def test_a_record_whose_grants_box_could_not_list_keeps_them_until_a_read_does(self, box_api, db, checkpoints) -> None:
        """A collaborator list read in part says nothing about who may read the file: its stored grants stay, the read is
        incomplete so the account is read again, and the next read that lists them takes the stale one off."""
        for user_id in (ALICE, BOB):
            add(box_api, db, user_id)
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_file("file-zs", "shared.txt", "u-zed")
        box_api.collaborate("file-zs", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.collaborations["file-zs"] = []
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/files/file-zs/collaborations", 503, times=100, as_user="u-zed")

        await connector.run_sync()

        assert "file-zs" in db.readable(EMAIL[BOB])                    # not known to be stale yet
        assert not drive_grant(db, "u-zed")                              # so zed is read again
        box_api.faults.clear()
        await connector.run_sync()
        assert over_shares(box_api, db, [ALICE, BOB]) == {}
        assert drive_grant(db, "u-zed")

    @pytest.mark.parametrize("kind", ["connector full", "platform full"])
    async def test_a_full_sync_reread_cut_short_is_repeated_by_the_next_run(self, box_api, db, checkpoints, kind) -> None:
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")                                        # a PipesHub user at first: its walk stores both
        box_api.add_file("file-co", "handbook.pdf", "u-zed")
        share_with_everyone(box_api, "file-co")
        box_api.add_file("file-co2", "policy.pdf", "u-zed")
        share_with_everyone(box_api, "file-co2")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == set()
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/files/file-co2", 503, times=100, as_user="u-zed")

        await run_kind(kind, connector, checkpoints, db)                 # the return, seen by a full sync; file-co2 not read

        assert connector.full_sync_coverage().complete is True           # what it did not read is kept, not unlinked
        assert "file-co2" in db.records and not drive_grant(db, "u-zed")
        box_api.faults.clear()
        await run_kind(kind, connector, checkpoints, db)                 # zed is still without its drive grant: read again
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == {"file-co", "file-co2"}
        assert drive_grant(db, "u-zed")

    @staticmethod
    async def zed_returns_with_two_shared_files(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
        """zed, a PipesHub user at first, stored two files shared with everyone and left PipesHub; it was hidden and is active again.
        alice owns a file of her own."""
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        box_api.add_file("file-co", "handbook.pdf", "u-zed")
        share_with_everyone(box_api, "file-co")
        box_api.add_file("file-co2", "policy.pdf", "u-zed")
        share_with_everyone(box_api, "file-co2")
        box_api.add_file("file-old", "old.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        box_api.set_status("u-zed", "active")
        return connector

    async def test_a_returning_accounts_record_that_always_fails_does_not_keep_every_run_a_full_sync(
        self, box_api, db, checkpoints,
    ) -> None:
        """One of zed's records answers 500 on every read. A platform full run sees the return, the scheduled runs follow,
        then another platform full run: the connector gets back to incremental runs and to unlinking what Box deleted."""
        connector = await self.zed_returns_with_two_shared_files(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-co2", 500, times=100_000, as_user="u-zed")

        await platform_full_sync_unlinking(connector, checkpoints, db)   # sees the return; file-co2 cannot be read
        box_api.items.pop("file-old")                                    # alice deletes it; a full sync reads no events
        saved = []
        for _ in range(4):
            await connector.run_sync()
            saved.append(checkpoints.cursor() is not None)
        await platform_full_sync_unlinking(connector, checkpoints, db)

        assert all(saved), f"position saved after each scheduled run: {saved}"
        assert "file-old" not in db.records
        assert "file-co2" in db.records                                  # never read: kept as it was
        assert not drive_grant(db, "u-zed")                              # so zed is still read again each run

    async def test_a_record_that_always_fails_leaves_incremental_runs_and_the_next_full_sync_whole(self, box_api, db, checkpoints) -> None:
        connector = await self.zed_returns_with_two_shared_files(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-co2", 500, times=100_000, as_user="u-zed")
        incremental = []
        for _ in range(3):
            await connector.run_sync()
            incremental.append(checkpoints.cursor() is not None)
        checkpoints.sync_points.clear()                                  # a connector full sync (the position is too old, say)
        after_full = []
        for _ in range(4):
            await connector.run_sync()
            after_full.append(checkpoints.cursor() is not None)

        assert all(incremental) and all(after_full), (incremental, after_full)

    async def test_a_cut_short_reread_whose_unread_records_cannot_be_kept_leaves_the_full_sync_incomplete(
        self, box_api, db, checkpoints,
    ) -> None:
        """When the records the re-read did not get to cannot be looked up to be kept, nothing may be unlinked."""
        connector = await self.zed_returns_with_two_shared_files(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-co2", 500, times=100, as_user="u-zed")
        db.fail_lookup_softly_for.add("file-co2")

        graph, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert unlinked == [] and "file-co2" in db.records

    @pytest.mark.parametrize("fault", ["stored records read", "record write"])
    async def test_a_full_sync_reread_a_store_failure_cuts_short_unlinks_nothing(self, box_api, db, checkpoints, fault) -> None:
        """A re-read that cannot tell which records it left unread (its read of the stored records failed), or that lost a
        write, keeps nothing it can vouch for: the full sync is incomplete, so nothing is unlinked."""
        connector = await self.zed_returns_with_two_shared_files(box_api, db, checkpoints)
        if fault == "stored records read":
            db.failing.add("get_records_owned_by")
        else:
            db.fail_write_for.add("file-co")

        graph, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert unlinked == [] and {"file-co", "file-co2"} <= set(db.records)
        db.failing.discard("get_records_owned_by")
        db.fail_write_for.clear()
        await platform_full_sync_unlinking(connector, checkpoints, db)
        assert {"file-co", "file-co2"} <= db.readable(EMAIL[ALICE])

    async def test_accounts_read_again_by_a_full_sync_already_incomplete_still_get_their_drive_grant(self, box_api, db, checkpoints) -> None:
        """Each account read again keeps its own read state: a run made incomplete by another part of Box does not make
        every account read after it look cut short and read again by the next run."""
        add(box_api, db, ALICE)
        for user_id in ("u-zed", "u-yan"):
            add(box_api, db, user_id)
            box_api.add_file(f"file-{user_id}", "handbook.pdf", user_id)
            share_with_everyone(box_api, f"file-{user_id}")
        box_api.add_folder("fold-a", "Plans", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        for user_id in ("u-zed", "u-yan"):
            db.active_emails.discard(mail(user_id))
            box_api.set_status(user_id, "inactive")
        await connector.run_sync()
        for user_id in ("u-zed", "u-yan"):
            box_api.set_status(user_id, "active")
        box_api.fail("GET", "/2.0/folders/fold-a/items", 503, times=100, as_user=ALICE)

        await run_kind("connector full", connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False          # alice's folder could not be read
        assert drive_grant(db, "u-zed") and drive_grant(db, "u-yan")

    async def test_an_incremental_run_repeats_a_full_sync_reread_cut_short(self, box_api, db, checkpoints) -> None:
        """The position was saved before (a connector full sync is not the first run), so the run after the cut-short full
        sync can be an incremental one: it finds zed linked without its drive grant and restores it."""
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        box_api.add_file("file-co", "handbook.pdf", "u-zed")
        share_with_everyone(box_api, "file-co")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        box_api.set_status("u-zed", "active")
        saved = dict(checkpoints.sync_points)
        box_api.fail("GET", "/2.0/files/file-co", 503, times=100, as_user="u-zed")
        checkpoints.sync_points.clear()
        await connector.run_sync()                                       # a connector full sync, cut short
        assert db.readable(EMAIL[ALICE]) == set()
        box_api.faults.clear()
        checkpoints.sync_points.update(saved)                            # an earlier position: the next run is incremental

        await connector.run_sync()

        assert db.readable(EMAIL[ALICE]) == {"file-co"}
        assert drive_grant(db, "u-zed")

    async def test_a_full_sync_that_cannot_read_pipeshub_users_fails_and_the_next_run_reads_the_account(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        box_api.add_file("file-co", "handbook.pdf", "u-zed")
        share_with_everyone(box_api, "file-co")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        box_api.set_status("u-zed", "active")
        db.fail_active_users = True
        checkpoints.sync_points.clear()

        with pytest.raises(RuntimeError):
            await connector.run_sync()

        assert checkpoints.cursor() is None and not drive_grant(db, "u-zed")
        db.fail_active_users = False
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == {"file-co"}

    async def test_a_full_sync_that_cannot_tell_who_is_owed_a_read_unlinks_nothing(self, box_api, db, checkpoints) -> None:
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        box_api.add_file("file-co", "handbook.pdf", "u-zed")
        share_with_everyone(box_api, "file-co")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/files/file-co", 503, times=100, as_user="u-zed")
        await connector.run_sync()                                       # zed's restore is cut short: no drive grant
        assert not drive_grant(db, "u-zed")
        box_api.faults.clear()
        db.failing.add("get_record_group_grantees")

        graph, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False
        assert unlinked == [] and "file-co" in db.records
        db.failing.discard("get_record_group_grantees")
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == {"file-co"}


class TestWhatACutShortRereadDecides:
    """A returning account's re-read cut short by a fault that lasts, in the platform full run whose unlink follows: what
    Box answered is decided as in a whole read, what Box says is gone is left to the unlink, and what it answered but the
    read cannot decide stays as stored, at its stored place, kept from the unlink with what it did not get to."""

    @staticmethod
    async def away_and_back(box_api: FakeBoxApi, connector: BoxConnector, user_id: str, *, keep: bool) -> None:
        """The account is deactivated (kept available or not), a run withdraws it, and it is made active again."""
        box_api.set_status(user_id, "inactive", keep_available=keep)
        await connector.run_sync()
        box_api.set_status(user_id, "active")

    async def zed_shared_world(self, box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, *,
                                folder: bool) -> BoxConnector:
        """zed, a PipesHub user at first, stored content shared with everyone, left PipesHub, was hidden and is active again."""
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        if folder:
            box_api.add_folder("fold-co", "Policies", "u-zed")
            share_with_everyone(box_api, "fold-co")
            box_api.add_file("file-in", "leave.pdf", "u-zed", parent="fold-co")
        else:
            box_api.add_file("file-co", "handbook.pdf", "u-zed")
            share_with_everyone(box_api, "file-co")
        box_api.add_file("file-co2", "policy.pdf", "u-zed")
        share_with_everyone(box_api, "file-co2")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        box_api.set_status("u-zed", "active")
        return connector

    async def test_a_shared_file_whose_collaborators_cannot_be_listed_survives_the_return_run(self, box_api, db, checkpoints) -> None:
        connector = await self.zed_shared_world(box_api, db, checkpoints, folder=False)
        box_api.fail("GET", "/2.0/files/file-co/collaborations", 503, times=100_000, as_user="u-zed")

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert "file-co" in db.records, unlinked
        box_api.faults.clear()
        for _ in range(2):
            await connector.run_sync()                                   # zed, without its drive grant, is read again
        assert {"file-co", "file-co2"} <= db.readable(EMAIL[ALICE])
        assert over_with_links(box_api, db, [ALICE]) == {}

    async def test_a_file_under_a_shared_folder_whose_read_fails_survives_the_return_run(self, box_api, db, checkpoints) -> None:
        connector = await self.zed_shared_world(box_api, db, checkpoints, folder=True)
        box_api.fail("GET", "/2.0/folders/fold-co", 503, times=100_000, as_user="u-zed")

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert {"fold-co", "file-in"} <= set(db.records), unlinked
        box_api.faults.clear()
        for _ in range(2):
            await connector.run_sync()
        assert {"fold-co", "file-in", "file-co2"} <= db.readable(EMAIL[ALICE])
        assert over_with_links(box_api, db, [ALICE]) == {}

    async def test_a_shared_folder_whose_collaborators_cannot_be_listed_keeps_itself_and_what_is_under_it(
        self, box_api, db, checkpoints,
    ) -> None:
        """Box answered the folder but listed its collaborators only in part: the read cannot vouch for the folder's
        grants, the share with everyone included, so the folder and what is under it stay as stored until a read lists them."""
        connector = await self.zed_shared_world(box_api, db, checkpoints, folder=True)
        box_api.fail("GET", "/2.0/folders/fold-co/collaborations", 503, times=100_000, as_user="u-zed")

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert {"fold-co", "file-in"} <= set(db.records), unlinked
        box_api.faults.clear()
        for _ in range(2):
            await connector.run_sync()
        assert {"fold-co", "file-in", "file-co2"} <= db.readable(EMAIL[ALICE])
        assert over_with_links(box_api, db, [ALICE]) == {}

    async def test_a_file_under_a_folder_whose_read_fails_stays_for_a_reader_inactive_in_pipeshub(self, box_api, db, checkpoints) -> None:
        """bob, inactive in PipesHub (his Box account active, so linked, not walked), reads file-plan through zed's folder."""
        for user_id in (ALICE, BOB, "u-zed"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", BOB)
        box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        db.active_emails.discard(EMAIL[BOB])
        await self.away_and_back(box_api, connector, "u-zed", keep=True)
        box_api.fail("GET", "/2.0/folders/fold-team", 503, times=100_000, as_user="u-zed")

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert {"fold-team", "file-plan"} <= set(db.records), unlinked
        box_api.faults.clear()
        db.active_emails.add(EMAIL[BOB])
        for _ in range(2):
            await connector.run_sync()
        assert {"fold-team", "file-plan"} <= db.readable(EMAIL[BOB])

    async def test_control_a_walked_reader_keeps_a_file_whose_collaborators_cannot_be_listed_as_its_owner(
        self, box_api, db, checkpoints,
    ) -> None:
        for user_id in (ALICE, BOB):
            add(box_api, db, user_id)
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_file("file-zs", "shared.txt", "u-zed")
        box_api.collaborate("file-zs", BOB)
        box_api.add_file("file-co2", "policy.pdf", "u-zed")
        share_with_everyone(box_api, "file-co2")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await self.away_and_back(box_api, connector, "u-zed", keep=True)
        box_api.fail("GET", "/2.0/files/file-zs/collaborations", 503, times=100_000, as_user="u-zed")

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert "file-zs" in db.readable(EMAIL[BOB]), unlinked
        assert over_with_links(box_api, db, [ALICE, BOB]) == {}

    async def zed_with_a_file_box_deletes(self, box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, *,
                                          company: bool) -> BoxConnector:
        for user_id in (ALICE, BOB, "u-zed"):
            add(box_api, db, user_id)
        box_api.add_file("file-gone", "old-plan.txt", "u-zed")
        if company:
            share_with_everyone(box_api, "file-gone")
        else:
            box_api.collaborate("file-gone", BOB)
        box_api.add_file("file-co2", "policy.pdf", "u-zed")
        share_with_everyone(box_api, "file-co2")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        await self.away_and_back(box_api, connector, "u-zed", keep=True)
        return connector

    @pytest.mark.parametrize("company", [False, True], ids=["shared with bob", "shared with everyone"])
    async def test_a_record_box_deleted_is_not_kept_by_a_reread_cut_short_elsewhere(self, box_api, db, checkpoints, company) -> None:
        """Box answers 404 for it: its final answer, which leaves it to the unlink, as on main."""
        connector = await self.zed_with_a_file_box_deletes(box_api, db, checkpoints, company=company)
        assert "file-gone" in db.readable(EMAIL[ALICE] if company else EMAIL[BOB])
        box_api.items.pop("file-gone")                                   # deleted in Box; a full sync reads no events
        box_api.collaborations.pop("file-gone", None)
        box_api.fail("GET", "/2.0/files/file-co2", 500, times=100_000, as_user="u-zed")

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)   # sees the return; file-co2 not read

        assert "file-gone" in unlinked and over_with_links(box_api, db, [ALICE, BOB]) == {}
        for _ in range(3):
            await connector.run_sync()
        await platform_full_sync_unlinking(connector, checkpoints, db)  # the fault lasts
        assert "file-co2" in db.records and over_with_links(box_api, db, [ALICE, BOB]) == {}

    async def test_control_a_record_box_deleted_is_unlinked_when_the_reread_completes(self, box_api, db, checkpoints) -> None:
        connector = await self.zed_with_a_file_box_deletes(box_api, db, checkpoints, company=False)
        box_api.items.pop("file-gone")
        box_api.collaborations.pop("file-gone", None)

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert "file-gone" in unlinked and over_with_links(box_api, db, [ALICE, BOB]) == {}

    @pytest.mark.parametrize("nest_reader", ["u-alice", "u-yan"], ids=["a pipeshub user reads the subfolder", "an outside account does"])
    @pytest.mark.parametrize("kind", ["incremental", "platform full"])
    async def test_a_file_moved_under_a_kept_folder_while_away_is_not_read_through_its_stored_grant(
        self, box_api, db, checkpoints, kind, nest_reader,
    ) -> None:
        """While zed is away, with no event, bob's share of fold-bob is removed and file-mine is moved from zed's private folder
        into fold-nest, inside fold-bob. fold-bob's read keeps failing, so the read cannot vouch for fold-bob's grants: what
        is under it stays as stored, and file-mine stays private until a read of fold-bob succeeds."""
        for user_id in (ALICE, BOB):
            add(box_api, db, user_id)
        add(box_api, db, "u-yan", pipeshub=False)
        add(box_api, db, "u-zed")                                        # a PipesHub user at first: its walk stores all
        box_api.add_folder("fold-bob", "Bob's", "u-zed")
        box_api.collaborate("fold-bob", BOB)
        box_api.add_folder("fold-nest", "Nested", "u-zed", parent="fold-bob")
        box_api.collaborate("fold-nest", nest_reader)
        box_api.add_folder("fold-own", "Mine", "u-zed")
        box_api.add_file("file-mine", "salaries.xlsx", "u-zed", parent="fold-own")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-mine" not in db.readable(EMAIL[BOB])
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.collaborations["fold-bob"] = []
        box_api.items["file-mine"]["parent"] = "fold-nest"
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")

        await run_kind(kind, connector, checkpoints, db)

        assert "file-mine" not in db.readable(EMAIL[BOB]), (kind, sorted(db.readable(EMAIL[BOB])))

    async def test_a_file_moved_while_away_into_a_folder_whose_read_fails_is_not_kept_at_its_old_place(self, box_api, db, checkpoints) -> None:
        """While zed is away, with no event, file-plan is moved from the folder bob reads into zed's private folder, whose read
        then keeps failing. The read cannot decide file-plan (its folder's grants are unknown), and Box has it elsewhere, so
        its stored place under bob's folder is not kept past the platform unlink either."""
        for user_id in (ALICE, BOB, "u-zed"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", BOB)
        box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
        box_api.add_folder("fold-own", "Mine", "u-zed")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-plan" in db.readable(EMAIL[BOB])
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items["file-plan"]["parent"] = "fold-own"
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/folders/fold-own", 500, times=100_000, as_user="u-zed")

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert "file-plan" in unlinked and "fold-own" in db.records          # the folder itself is kept, unread
        assert over_with_links(box_api, db, [ALICE, BOB]) == {}

    @pytest.mark.parametrize("item", ["file", "folder"])
    async def test_what_a_cut_short_reread_did_answer_is_not_kept_under_its_old_place(self, box_api, db, checkpoints, item) -> None:
        """A record moved out of a shared folder while zed was away, with no event: answered, and read by nobody in
        PipesHub, so the platform unlink takes it, as when the read is whole. Kept, it would inherit its old folder's grant."""
        for user_id in (ALICE, BOB, "u-zed"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", BOB)
        box_api.add_folder("fold-own", "Mine", "u-zed")
        if item == "file":
            box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
            moved = "file-plan"
        else:
            box_api.add_folder("fold-sub", "Sub", "u-zed", parent="fold-team")
            box_api.add_file("file-in", "in.txt", "u-zed", parent="fold-sub")
            moved = "fold-sub"
        box_api.add_file("file-co2", "policy.pdf", "u-zed")
        share_with_everyone(box_api, "file-co2")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items[moved]["parent"] = "fold-own"
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/files/file-co2", 500, times=100_000, as_user="u-zed")

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is True and "file-co2" in db.records
        assert moved in unlinked and over_with_links(box_api, db, [ALICE, BOB]) == {}

    async def share_removed_in_team(self, box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
                                    monkeypatch: pytest.MonkeyPatch, *, item: str, also: str | None = None,
                                    ) -> tuple[BoxConnector, str, list[str]]:
        """zed's fold-team, which bob reads, holds an item alice has a direct share on (and ``also``, if given). bob is
        not walked (inactive in PipesHub), so the re-read decides. While zed is away, with no event, Box removes alice's
        share. Writes replace a record's grants, as the processor's do."""
        replacing_writes(db, monkeypatch)
        for user_id in (ALICE, BOB, "u-zed"):
            add(box_api, db, user_id)
        if also:
            add(box_api, db, also, pipeshub=False)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", BOB)
        if item == "file":
            box_api.add_file("file-b", "b.txt", "u-zed", parent="fold-team")
            target, inside = "file-b", []
        else:
            box_api.add_folder("fold-sub", "Sub", "u-zed", parent="fold-team")
            box_api.add_file("file-in", "in.txt", "u-zed", parent="fold-sub")
            target, inside = "fold-sub", ["file-in"]
        for user_id in (ALICE, also) if also else (ALICE,):
            box_api.collaborate(target, user_id)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {target, *inside} <= db.readable(EMAIL[ALICE])
        db.active_emails.discard(EMAIL[BOB])
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.collaborations[target] = [c for c in box_api.collaborations[target] if c["accessible_by"]["id"] != ALICE]
        box_api.set_status("u-zed", "active")
        return connector, target, inside

    @pytest.mark.parametrize("failure", ["its list read in part", "its read failing"])
    @pytest.mark.parametrize("item", ["file", "folder"])
    @pytest.mark.parametrize("kind", ["incremental", "platform full"])
    async def test_a_share_box_removed_while_away_goes_though_the_folder_above_cannot_be_vouched_for(
        self, box_api, db, checkpoints, monkeypatch, kind, item, failure,
    ) -> None:
        """Back, fold-team's grants cannot be vouched for, but the item's own list is read in full and names no reader in
        PipesHub: its own grants go, alice's with them, and what it inherits stays as stored, so bob keeps it."""
        connector, target, inside = await self.share_removed_in_team(box_api, db, checkpoints, monkeypatch, item=item)
        path = "/2.0/folders/fold-team/collaborations" if failure == "its list read in part" else "/2.0/folders/fold-team"
        box_api.fail("GET", path, 503, times=100_000, as_user="u-zed")

        await run_kind(kind, connector, checkpoints, db)

        assert not {target, *inside} & db.readable(EMAIL[ALICE]), sorted(db.readable(EMAIL[ALICE]))
        assert {"fold-team", target, *inside} <= set(db.records) and {target, *inside} <= db.readable(EMAIL[BOB])

    @pytest.mark.parametrize("kind", ["incremental", "platform full"])
    async def test_a_record_still_shared_with_a_reader_is_written_with_only_its_own_grants_where_it_is_stored(
        self, box_api, db, checkpoints, monkeypatch, kind,
    ) -> None:
        """As above, with carol's direct share on file-b left in place: file-b is written where it is stored, with its own
        grants from Box, so carol reads it and alice does not."""
        connector, _, _ = await self.share_removed_in_team(box_api, db, checkpoints, monkeypatch, item="file", also=CAROL)
        box_api.fail("GET", "/2.0/folders/fold-team/collaborations", 503, times=100_000, as_user="u-zed")
        mark = len(db.record_batches)

        await run_kind(kind, connector, checkpoints, db)

        assert "file-b" in written_since(db, mark) and db.records["file-b"].parent_external_record_id == "fold-team"
        assert "file-b" in db.readable(EMAIL[CAROL]) and "file-b" not in db.readable(EMAIL[ALICE])

    @pytest.mark.parametrize("kind", ["incremental", "platform full"])
    async def test_a_record_still_shared_with_a_reader_that_box_moved_under_a_folder_that_cannot_be_vouched_for_keeps_its_stored_place(
        self, box_api, db, checkpoints, monkeypatch, kind,
    ) -> None:
        """While zed is away, with no event, bob's share of fold-bob and alice's of file-mine are removed, and file-mine,
        still shared with carol, is moved from zed's private folder into fold-nest inside fold-bob, whose read then keeps
        failing. Written there, file-mine would take on fold-bob's stale grant. A run that unlinks nothing writes it at its
        stored place with its own grants, so alice's goes; a platform full run leaves it to its unlink."""
        replacing_writes(db, monkeypatch)
        for user_id in (ALICE, BOB, "u-zed"):
            add(box_api, db, user_id)
        add(box_api, db, CAROL, pipeshub=False)
        box_api.add_folder("fold-bob", "Bob's", "u-zed")
        box_api.collaborate("fold-bob", BOB)
        box_api.add_folder("fold-nest", "Nested", "u-zed", parent="fold-bob")
        box_api.add_folder("fold-own", "Mine", "u-zed")
        box_api.add_file("file-mine", "salaries.xlsx", "u-zed", parent="fold-own")
        box_api.collaborate("file-mine", CAROL)
        box_api.collaborate("file-mine", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-mine" in db.readable(EMAIL[ALICE]) and "file-mine" not in db.readable(EMAIL[BOB])
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.collaborations["fold-bob"] = []
        box_api.collaborations["file-mine"] = [c for c in box_api.collaborations["file-mine"] if c["accessible_by"]["id"] != ALICE]
        box_api.items["file-mine"]["parent"] = "fold-nest"
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")

        await run_kind(kind, connector, checkpoints, db)

        assert "file-mine" not in db.readable(EMAIL[BOB]) | db.readable(EMAIL[ALICE]), sorted(db.readable(EMAIL[BOB]))
        if kind == "incremental":
            assert db.records["file-mine"].parent_external_record_id == "fold-own" and "file-mine" in db.readable(EMAIL[CAROL])

    async def test_a_record_still_shared_with_a_reader_that_box_moved_is_left_to_the_platform_unlink(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        """While zed is away, with no event, file-plan, shared with carol, is moved from the folder bob reads into zed's
        private folder, whose read then keeps failing. A platform full run does not write it at its stored place, where
        bob's grant would reach it past the unlink: the unlink takes it."""
        replacing_writes(db, monkeypatch)
        for user_id in (BOB, "u-zed"):
            add(box_api, db, user_id)
        add(box_api, db, CAROL, pipeshub=False)
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", BOB)
        box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
        box_api.collaborate("file-plan", CAROL)
        box_api.add_folder("fold-own", "Mine", "u-zed")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items["file-plan"]["parent"] = "fold-own"
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/folders/fold-own", 500, times=100_000, as_user="u-zed")

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert "file-plan" in unlinked and "file-plan" not in db.readable(EMAIL[BOB])

    async def moved_with_alices_share_removed(self, box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
                                              monkeypatch: pytest.MonkeyPatch, *, item: str, carol: str,
                                              ) -> tuple[BoxConnector, str, list[str]]:
        """While zed is away, with no event, Box moves file-plan (or fold-sub and the file in it) out of fold-team, which bob
        reads, into fold-dest, and removes alice's share of it; carol's stays unless ``carol`` is "none". Back, zed's read
        of fold-dest keeps failing. bob is not walked (inactive in PipesHub)."""
        replacing_writes(db, monkeypatch)
        for user_id in (ALICE, BOB, "u-zed"):
            add(box_api, db, user_id)
        add(box_api, db, CAROL, pipeshub=carol == "walked")
        box_api.add_folder("fold-team", "Team", "u-zed")
        box_api.collaborate("fold-team", BOB)
        box_api.add_folder("fold-up", "Up", "u-zed")
        box_api.add_folder("fold-dest", "Dest", "u-zed", parent="fold-up")
        if item == "file":
            box_api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
            top, inside = "file-plan", ["file-plan"]
        else:
            box_api.add_folder("fold-sub", "Sub", "u-zed", parent="fold-team")
            box_api.add_file("file-in", "in.txt", "u-zed", parent="fold-sub")
            top, inside = "fold-sub", ["fold-sub", "file-in"]
        for user_id in (ALICE, CAROL) if carol != "none" else (ALICE,):
            box_api.collaborate(top, user_id)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        db.active_emails.discard(EMAIL[BOB])
        db.active_emails.discard(mail("u-zed"))
        box_api.set_status("u-zed", "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items[top]["parent"] = "fold-dest"
        box_api.collaborations[top] = [c for c in box_api.collaborations[top] if c["accessible_by"]["id"] != ALICE]
        box_api.set_status("u-zed", "active")
        box_api.fail("GET", "/2.0/folders/fold-dest", 503, times=100_000, as_user="u-zed")
        return connector, top, inside

    @pytest.mark.parametrize("carol", ["outside", "none"])
    @pytest.mark.parametrize("item", ["file", "folder"])
    @pytest.mark.parametrize("kind", ["incremental", "connector full", "platform full"])
    async def test_a_share_box_removed_from_a_record_it_moved_goes_in_a_run_that_unlinks_nothing(
        self, box_api, db, checkpoints, monkeypatch, kind, item, carol,
    ) -> None:
        """In the same run, dan's listing of his folder fails, so a full sync is incomplete and unlinks nothing. The record
        stays where it is stored, without alice's share, and carol, outside PipesHub, keeps hers."""
        connector, top, inside = await self.moved_with_alices_share_removed(box_api, db, checkpoints, monkeypatch, item=item,
                                                                            carol=carol)
        add(box_api, db, DAN)
        box_api.add_folder("fold-dan", "Dan's", DAN)
        box_api.fail("GET", "/2.0/folders/fold-dan/items", 503, times=100_000, as_user=DAN)

        await run_kind(kind, connector, checkpoints, db)

        assert not set(inside) & db.readable(EMAIL[ALICE]), sorted(db.readable(EMAIL[ALICE]))
        assert db.records[top].parent_external_record_id == "fold-team"
        if carol != "none":
            assert set(inside) <= db.readable(EMAIL[CAROL]), sorted(db.readable(EMAIL[CAROL]))
        if kind != "incremental":
            assert connector.full_sync_coverage().complete is False

    @pytest.mark.parametrize("unlink", ["it runs", "it does not run"])
    async def test_a_walked_collaborator_of_a_record_box_moved_keeps_it_through_a_platform_full_run(
        self, box_api, db, checkpoints, monkeypatch, unlink,
    ) -> None:
        """carol is a PipesHub user, so the platform full run walks her and writes what she reads: what the re-read sets
        aside takes nothing from her, whether the run ends complete or not."""
        connector, top, inside = await self.moved_with_alices_share_removed(box_api, db, checkpoints, monkeypatch, item="file",
                                                                            carol="walked")
        if unlink == "it does not run":
            add(box_api, db, DAN)
            box_api.add_folder("fold-dan", "Dan's", DAN)
            box_api.fail("GET", "/2.0/folders/fold-dan/items", 503, times=100_000, as_user=DAN)

        await platform_full_sync_unlinking(connector, checkpoints, db)

        assert "file-plan" in db.readable(EMAIL[CAROL]) and "file-plan" not in db.readable(EMAIL[ALICE])


class TestMassAbsence:
    async def test_mass_absence_waits_for_agreeing_reads(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db, CAROL)
        staff = [f"u-{n:02d}" for n in range(30)]
        for user_id in staff:
            box_api.add_user(user_id, f"{user_id}@acme.test")
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        await connector.run_sync()
        assert len(db.app_users) == 31
        # 12 of 31 linked accounts vanish from the list at once: more than max(10, 10 %).
        for user_id in staff[:12]:
            box_api.delete_user(user_id)
        box_api.set_status(CAROL, "inactive")

        await connector.run_sync()

        assert db.withdrawn == [(EMAIL[CAROL], True)]           # listed unable to sign in: that is evidence
        assert connector.notify.await_count == 1
        await connector.run_sync()
        assert len(db.withdrawn) == 1
        await connector.run_sync()                               # the third complete list that agrees
        assert {email for email, _ in db.withdrawn} == {EMAIL[CAROL], *(f"{u}@acme.test" for u in staff[:12])}
        assert all(drop for _, drop in db.withdrawn)
        assert connector.notify.await_count == 1

    async def test_a_different_missing_set_each_read_notifies_once(self, box_api, db, checkpoints) -> None:
        staff = [f"u-s{n:03d}" for n in range(100)]
        for user_id in staff:
            add(box_api, db, user_id, pipeshub=False)
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        await connector.run_sync()
        for start in (0, 1, 2, 3):                                       # a list Box cuts short at a different place each time
            listed = dict(box_api.users)
            box_api.users = {k: v for k, v in listed.items() if k not in staff[start:start + 11]}
            await connector.run_sync()
            box_api.users = listed

        assert db.withdrawn == []
        assert connector.notify.await_count == 1

    async def test_a_platform_full_run_during_a_hold_does_not_tell_the_owner_again(self, box_api, db, checkpoints) -> None:
        add(box_api, db, ALICE)
        staff = [f"u-h{n:03d}" for n in range(100)]
        for user_id in staff:
            add(box_api, db, user_id, pipeshub=False)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        connector.notify = AsyncMock()
        held = {user_id: box_api.users.pop(user_id) for user_id in staff[:11]}     # Box leaves 11 out of its list
        await connector.run_sync()
        assert connector.notify.await_count == 1

        await platform_full_sync_unlinking(connector, checkpoints, db)   # its prep deletes the hold's count
        await platform_full_sync_unlinking(connector, checkpoints, db)   # the platform's one retry of an incomplete run

        assert all(mail(user_id) in db.app_users for user_id in held)
        assert connector.notify.await_count == 1
        box_api.users.update(held)
        await connector.run_sync()                                       # the hold ends ...
        for user_id in staff[:11]:
            box_api.users.pop(user_id)
        await connector.run_sync()                                       # ... so the next one is told
        assert connector.notify.await_count == 2

    @staticmethod
    def held_world(box_api: FakeBoxApi, db: FakeBoxRecordsDb) -> list[str]:
        add(box_api, db, ALICE)
        staff = [f"u-h{n:03d}" for n in range(100)]
        for user_id in staff:
            add(box_api, db, user_id, pipeshub=False)
        return staff

    async def test_a_failed_read_of_the_hold_note_tells_nobody_and_withdraws_nobody(self, box_api, db, checkpoints) -> None:
        staff = self.held_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        for user_id in staff[:11]:
            box_api.users.pop(user_id)
        connector.notify = AsyncMock()
        connector.config_service.fail_kv = True

        await connector.run_sync()

        titles = [c.kwargs["title"] for c in connector.notify.await_args_list]
        assert not [t for t in titles if "held back removing many users" in t] and db.withdrawn == []
        assert titles == [connector._notification_title(INCOMPLETE)]     # the run's own: the store is down
        connector.notify.reset_mock()
        connector.config_service.fail_kv = False
        await connector.run_sync()
        assert connector.notify.await_count == 1 and checkpoints.kv[HOLD_TOLD]["told"] is True
        await connector.run_sync()                                       # the third agreeing list: withdrawn now
        assert {e for e, _ in db.withdrawn} == {mail(user_id) for user_id in staff[:11]}

    async def test_a_hold_note_the_store_refuses_still_tells_the_owner_once(self, box_api, db, checkpoints) -> None:
        staff = self.held_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        for user_id in staff[:11]:
            box_api.users.pop(user_id)
        connector.notify = AsyncMock()
        original = connector.config_service.set_config

        async def set_config(path: str, value: object, **kw: object) -> bool:
            return False if path == HOLD_TOLD else await original(path, value, **kw)

        connector.config_service.set_config = set_config
        await connector.run_sync()
        await connector.run_sync()

        assert connector.notify.await_count == 1 and HOLD_TOLD not in checkpoints.kv

    async def test_a_hold_note_refused_then_saved_when_the_hold_ends_lets_the_next_hold_tell_the_owner(self, box_api, db, checkpoints) -> None:
        staff = self.held_world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        connector.notify = AsyncMock()
        original = connector.config_service.set_config
        refused: list[object] = []

        async def set_config(path: str, value: object, **kw: object) -> bool:
            if path == HOLD_TOLD and not refused:
                refused.append(value)
                return False                                             # the store refuses the first note
            return await original(path, value, **kw)

        connector.config_service.set_config = set_config
        held = {uid: box_api.users.pop(uid) for uid in staff[:11]}
        await connector.run_sync()                                       # a hold: told once, the note refused
        box_api.users.update(held)
        await connector.run_sync()                                       # the hold ends: the note is saved
        for uid in staff[11:22]:
            box_api.users.pop(uid)

        await connector.run_sync()                                       # another hold

        assert refused and connector.notify.await_count == 2

    async def test_platform_full_run_during_a_hold_keeps_the_held_accounts_content(
        self, box_api, db, checkpoints, monkeypatch,
    ) -> None:
        for n in range(89):
            add(box_api, db, f"u-s{n:03d}", pipeshub=False)
        held = [f"u-h{n:02d}" for n in range(11)]
        for user_id in held:
            add(box_api, db, user_id)                                    # PipesHub users with content of their own
            box_api.add_file(f"file-{user_id}", "mine.txt", user_id)
        connector = await ready_connector(db, checkpoints)
        connector.notify = AsyncMock()
        await platform_full_sync_unlinking(connector, checkpoints, db)
        assert all(db.readable(mail(u)) == {f"file-{u}"} for u in held)
        # Box's list leaves the 11 out while they still exist and can sign in: a list cut short that looks complete.
        rewrite_users(box_api, monkeypatch, lambda q, p: p.update(entries=[e for e in p["entries"] if e["id"] not in held]))
        await connector.run_sync()
        assert db.withdrawn == []

        graph, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert db.withdrawn == []
        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert unlinked == [] and under_shares(box_api, db, held) == {}
        monkeypatch.setattr(box_api, "_users", FakeBoxApi._users.__get__(box_api))    # the list is whole again
        await connector.run_sync()
        assert under_shares(box_api, db, held) == {}


class TestUserListPaging:
    async def test_users_paged_by_marker(self, box_api, db, checkpoints) -> None:
        # Box refuses an offset above 10,000, so an offset-paged list of this many never ends.
        for n in range(11_500):
            box_api.add_user(f"u-{n:05d}", f"user{n}@acme.test")
        connector = await ready_connector(db, checkpoints)

        users = await connector._sync_users()

        assert len(users) == 11_500
        assert connector._user_list_complete is True
        pages = box_api.calls("GET", "/2.0/users")
        assert len(pages) == 12
        for page in pages:
            assert page.query["usemarker"].lower() == "true"
            assert page.query["user_type"] == "managed"
            assert "offset" not in page.query
            assert {"status", "is_collaborated_content_available_when_owner_inactive"} <= set(page.query["fields"].split(","))


class TestPartialLists:
    async def _linked(self, box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
        for user_id in (ALICE, BOB, CAROL, DAN, "u-erin"):
            add(box_api, db, user_id)
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.collaborate("fold-a", CAROL)
        box_api.max_page = 2
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert len(db.app_users) == 5
        return connector

    async def test_user_entry_without_a_status_changes_nobody(self, box_api, db, checkpoints, monkeypatch) -> None:
        connector = await self._linked(box_api, db, checkpoints)
        cursor = dict(checkpoints.cursor())
        box_api.set_status(CAROL, "inactive")
        add(box_api, db, "u-frank")

        def drop_status(q: dict[str, str], payload: dict[str, Any]) -> None:
            for entry in payload["entries"]:
                if entry["id"] == BOB:
                    entry.pop("status", None)

        rewrite_users(box_api, monkeypatch, drop_status)
        await connector.run_sync()

        assert db.withdrawn == []
        assert mail("u-frank") not in db.app_users
        assert checkpoints.cursor()["cursor"] == cursor["cursor"]

    async def test_repeated_marker_changes_nobody(self, box_api, db, checkpoints, monkeypatch) -> None:
        connector = await self._linked(box_api, db, checkpoints)
        box_api.set_status(CAROL, "inactive")
        box_api.users.pop("u-erin")
        add(box_api, db, "u-frank")
        rewrite_users(box_api, monkeypatch, lambda q, p: p.update(next_marker="2") if q.get("marker") == "2" else None)

        await connector.run_sync()

        assert db.withdrawn == []
        assert mail("u-frank") not in db.app_users
        assert len(box_api.calls("GET", "/2.0/users")) < 10


class TestTheWalk:
    async def test_walk_skips_accounts_that_cannot_sign_in(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db, ALICE, DAN)
        box_api.set_status(DAN, "inactive")
        box_api.add_folder("fold-d", "Docs", ALICE)
        box_api.collaborate("fold-d", DAN)
        box_api.add_file("file-x", "dan.txt", DAN)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_file("file-y", "new.txt", DAN)
        box_api.add_event("UPLOAD", item_event("file-y", "new.txt", DAN), created_by={"type": "user", "id": DAN})

        await connector.run_sync()

        assert as_user(box_api, DAN) == []
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    @pytest.mark.parametrize("confirmed", [True, False], ids=["status-inactive", "status-active"])
    async def test_as_user_401_is_confirmed_before_final(self, box_api, db, checkpoints, confirmed) -> None:
        enterprise(box_api, db, ALICE, CAROL)
        box_api.add_file("file-a", "a.txt", ALICE)
        box_api.add_file("file-c", "c.txt", CAROL)
        # The list was read while carol could sign in; As-User for her now answers 401.
        box_api.listed_as[CAROL] = "active"
        if confirmed:
            box_api.set_status(CAROL, "inactive")
        else:
            box_api.refuse_as_user.add(CAROL)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()

        status_reads = box_api.calls("GET", f"/2.0/users/{CAROL}")
        assert len(status_reads) == 1
        assert status_reads[0].as_user is None
        assert status_reads[0].query.get("fields") == "status,is_collaborated_content_available_when_owner_inactive"
        # Confirmed unable to sign in: withdrawn in this run, as the next complete list would withdraw her.
        assert db.withdrawn == ([(EMAIL[CAROL], True)] if confirmed else [])
        # Not acted as again: every As-User call is box-sdk-gen 1.17's own retries of the drive read (its token
        # refreshes in between carry the As-User header too).
        assert {r.path for r in as_user(box_api, CAROL) if r.path != "/oauth2/token"} == {f"/2.0/folders/{ROOT_ID}"}
        assert "file-a" in db.records
        # Not confirmed, Box refuses this account alone: the rest was read, and all it sees is owed a read of its own.
        assert connector.full_sync_coverage().complete is True
        assert checkpoints.cursor() is not None
        marks = (checkpoints.kv.get(f"/services/connectors/{CONNECTOR_ID}/box/marks") or {}).get("marks") or []
        assert [(m["kind"], m["id"]) for m in marks] == ([] if confirmed else [("owner", CAROL)])

    @pytest.mark.parametrize("kept", [True, False], ids=["kept-available", "hidden"])
    async def test_account_found_unable_to_sign_in_mid_run_is_withdrawn_in_that_run(self, box_api, db, checkpoints, kept) -> None:
        everyone = [ALICE, CAROL]
        for user_id in everyone:
            add(box_api, db, user_id)
        box_api.add_folder("fold-c", "Carol's", CAROL)
        box_api.add_file("file-c", "c.txt", CAROL, parent="fold-c")
        box_api.collaborate("fold-c", ALICE)
        box_api.add_file("file-a", "a.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync_unlinking(connector, checkpoints, db)
        assert db.readable(EMAIL[ALICE]) == {"fold-c", "file-c", "file-a"}
        # The list was read before carol was deactivated; As-User for her answers 401, and her status says why.
        box_api.listed_as[CAROL] = "active"
        box_api.set_status(CAROL, "inactive", keep_available=kept)
        checkpoints.sync_points.clear()

        await connector.run_sync()                                       # a full sync with no unlink after it

        assert len(box_api.calls("GET", f"/2.0/users/{CAROL}")) == 1
        assert connector.full_sync_coverage().complete is True
        assert db.withdrawn == [(EMAIL[CAROL], True)]
        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}

    async def test_an_owner_found_unable_during_its_own_walk_shows_collaborators_nothing(self, box_api, db, checkpoints, monkeypatch) -> None:
        everyone = [ALICE, CAROL, BOB]                                   # carol is walked before bob
        for user_id in everyone:
            add(box_api, db, user_id)
        box_api.add_file("file-a", "a.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        # New since the last run: carol's folder shared with bob, and a second folder of hers.
        box_api.add_folder("fold-new", "Launch", CAROL)
        box_api.add_file("file-new", "plan.txt", CAROL, parent="fold-new")
        box_api.collaborate("fold-new", BOB)
        box_api.add_folder("fold-later", "Later", CAROL)
        deactivate_on(box_api, monkeypatch, CAROL, "/2.0/folders/fold-later/items")
        checkpoints.sync_points.clear()

        await connector.run_sync()                                       # a full sync; carol's 401 comes mid-walk

        assert db.withdrawn[-1] == (EMAIL[CAROL], True)
        assert over_shares(box_api, db, everyone) == {}

    async def test_an_account_outside_pipeshub_found_unable_during_its_reread_shows_nothing(self, box_api, db, checkpoints, monkeypatch) -> None:
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed", pipeshub=False)
        box_api.add_folder("fold-z", "Zed's", "u-zed")
        box_api.add_file("file-z1", "one.txt", "u-zed", parent="fold-z")
        box_api.add_file("file-z2", "two.txt", "u-zed", parent="fold-z")
        box_api.collaborate("fold-z", ALICE)
        box_api.collaborate("file-z1", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status("u-zed", "inactive")
        await connector.run_sync()
        assert db.readable(EMAIL[ALICE]) == set()
        box_api.set_status("u-zed", "active")
        deactivate_on(box_api, monkeypatch, "u-zed", "/2.0/files/file-z2")    # gone again between two re-reads

        await connector.run_sync()

        assert over_shares(box_api, db, [ALICE]) == {}

    async def test_the_next_run_withholds_an_owner_found_unable_mid_walk(self, box_api, db, checkpoints, monkeypatch) -> None:
        everyone = [ALICE, CAROL, BOB]
        for user_id in everyone:
            add(box_api, db, user_id)
        box_api.add_file("file-a", "a.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_folder("fold-new", "Launch", CAROL)
        box_api.add_file("file-new", "plan.txt", CAROL, parent="fold-new")
        box_api.collaborate("fold-new", BOB)
        box_api.add_folder("fold-later", "Later", CAROL)
        deactivate_on(box_api, monkeypatch, CAROL, "/2.0/folders/fold-later/items")
        checkpoints.sync_points.clear()
        await connector.run_sync()

        await connector.run_sync()                                       # the next run, incremental: the cursor was saved

        assert checkpoints.cursor() is not None
        assert over_shares(box_api, db, everyone) == {}

    async def test_an_inactive_account_leaves_the_full_sync_complete(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db, ALICE, DAN)
        box_api.set_status(DAN, "inactive")
        box_api.add_file("file-t", "plan.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert connector.full_sync_coverage().complete is True
        assert checkpoints.cursor() is not None
        box_api.items.pop("file-t")
        box_api.add_event("DELETE", item_event("file-t", "plan.txt", ALICE))

        await connector.run_sync()

        assert "file-t" not in db.records
        assert db.readable(EMAIL[ALICE]) == set()


class TestInactiveOwnersContent:
    async def test_inactive_owner_content_hidden_from_collaborators(self, box_api, db, checkpoints) -> None:
        # The owner was never linked, so a collaborator's walk wrote its content, with no drive group to hide it by.
        enterprise(box_api, db, ALICE, BOB)
        box_api.set_status(ALICE, "inactive", keep_available=True)
        box_api.add_folder("fold-s", "Shared", ALICE)
        box_api.add_file("file-s", "spec.md", ALICE, parent="fold-s")
        box_api.collaborate("fold-s", BOB)
        box_api.add_file("file-p", "private.txt", ALICE)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(EMAIL[BOB]) == {"fold-s", "file-s"}
        assert db.records["fold-s"].external_record_group_id is None

        # Keep-available turned off: Box logs no event for it.
        box_api.set_status(ALICE, "inactive", keep_available=False)
        await connector.run_sync()

        assert db.readable(EMAIL[BOB]) == set()
        assert db.readable(EMAIL[ALICE]) == set()

        box_api.set_status(ALICE, "active")
        await connector.run_sync()

        assert db.readable(EMAIL[BOB]) == {"fold-s", "file-s"}
        assert db.readable(EMAIL[ALICE]) == {"fold-s", "file-s", "file-p"}

    async def test_owner_deactivated_without_keep_available_is_hidden_on_the_next_run(self, box_api, db, checkpoints) -> None:
        enterprise(box_api, db, ALICE, BOB)
        box_api.add_folder("fold-s", "Shared", ALICE)
        box_api.add_file("file-s", "spec.md", ALICE, parent="fold-s")
        box_api.collaborate("fold-s", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert db.readable(EMAIL[BOB]) == {"fold-s", "file-s"}

        box_api.set_status(ALICE, "inactive")
        await connector.run_sync()

        assert db.readable(EMAIL[BOB]) == set()
        box_api.set_status(ALICE, "active")
        await connector.run_sync()
        assert db.readable(EMAIL[BOB]) == {"fold-s", "file-s"}

    async def test_hidden_owners_items_still_listed_to_a_collaborator_are_not_granted_again(self, box_api, db, checkpoints) -> None:
        # The list shows alice inactive and not kept available, but Box still answers her collaborator's listing with
        # her folder (it was read before her change reached it): the entry is not followed, so no grant comes back.
        add(box_api, db, ALICE)
        add(box_api, db, BOB)
        box_api.add_folder("fold-s", "Shared", ALICE)
        box_api.add_file("file-s", "spec.md", ALICE, parent="fold-s")
        box_api.collaborate("fold-s", BOB)
        connector = await ready_connector(db, checkpoints)
        await platform_full_sync_unlinking(connector, checkpoints, db)
        assert db.readable(EMAIL[BOB]) == {"fold-s", "file-s"}
        box_api.listed_as[ALICE] = "inactive"

        await platform_full_sync_unlinking(connector, checkpoints, db)

        assert db.readable(EMAIL[BOB]) == set()
        assert db.readable(EMAIL[ALICE]) == set()

    async def test_record_whose_stored_owner_was_never_written_is_hidden_by_its_drive(self, box_api, db, checkpoints) -> None:
        # Records written before owners were stored carry no owner, but sit in their owner's drive.
        everyone = [ALICE, BOB]
        for user_id in everyone:
            add(box_api, db, user_id)
        box_api.add_folder("fold-s", "Shared", ALICE)
        box_api.add_file("file-s", "spec.md", ALICE, parent="fold-s")
        box_api.collaborate("fold-s", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        for record in db.records.values():
            record.owners = []
        box_api.set_status(ALICE, "inactive")

        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert db.readable(EMAIL[BOB]) == set()

    async def test_a_full_sync_that_hides_an_owner_and_unlinks_nothing_asks_for_one_that_does(self, box_api, db, checkpoints) -> None:
        everyone = [ALICE, BOB]
        add(box_api, db, ALICE, status="inactive")                       # hidden from the first run on
        add(box_api, db, BOB)
        box_api.add_file("file-b", "b.txt", BOB)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()                                       # complete, but no unlink follows it

        assert checkpoints.cursor() is not None
        assert checkpoints.kv == CAUGHT_UP
        assert checkpoints.graph_provider.apps[CONNECTOR_ID] == {ConnectorStateKeys.PENDING_FULL_SYNC: True}
        checkpoints.graph_provider.apps.clear()
        await platform_full_sync_unlinking(connector, checkpoints, db)
        assert [value.get("complete") for key, value in checkpoints.kv.items() if key not in CAUGHT_UP] == [True]
        assert checkpoints.graph_provider.apps == {}
        assert over_shares(box_api, db, everyone) == {}

    async def test_one_ask_then_the_platform_run_notes_it_and_later_hidden_owners_ask_nothing(self, box_api, db, checkpoints) -> None:
        everyone = [ALICE, BOB]
        for user_id in everyone:
            add(box_api, db, user_id)
        add(box_api, db, "u-gone", status="inactive", pipeshub=False)    # hidden from the first list on
        add(box_api, db, CAROL, pipeshub=False)
        box_api.add_folder("fold-c", "Carol's", CAROL)
        box_api.add_file("file-c", "c.txt", CAROL, parent="fold-c")
        box_api.collaborate("fold-c", BOB)
        box_api.add_file("file-a", "a.txt", ALICE)
        asked = count_asks(checkpoints)
        connector = await ready_connector(db, checkpoints)

        await connector.run_sync()                                       # a connector full sync that hides `gone`
        assert asked == [CONNECTOR_ID] and MARKER not in checkpoints.kv
        await connector.run_sync()                                       # incremental, before the platform has run
        assert len(asked) == 2 and MARKER not in checkpoints.kv
        await platform_full_sync_unlinking(connector, checkpoints, db)   # its prep deletes the sync points, not KV keys
        assert checkpoints.kv.get(MARKER, {}).get("complete") is True and len(asked) == 2
        await platform_full_sync_unlinking(connector, checkpoints, db)   # another prep: the marker stays
        assert checkpoints.kv.get(MARKER, {}).get("complete") is True and len(asked) == 2

        box_api.set_status(CAROL, "inactive")                            # a newly hidden owner after the marker
        await connector.run_sync()
        await connector.run_sync()

        assert len(asked) == 2
        assert db.readable(EMAIL[BOB]) == set()
        assert over_shares(box_api, db, everyone) == {} and under_shares(box_api, db, everyone) == {}

    async def test_a_platform_run_that_spares_a_record_unread_notes_nothing(self, box_api, db, checkpoints) -> None:
        """A record the sweep spares is not written by the run, so its stored owner is not vouched for: the run does not
        note the marker, and a later run that hides an owner still asks for a full sync."""
        add(box_api, db, ALICE)
        add(box_api, db, BOB)
        add(box_api, db, CAROL, pipeshub=False)
        box_api.add_folder("fold-c", "Carol's", CAROL)
        box_api.add_file("file-c", "c.txt", CAROL, parent="fold-c")
        box_api.add_file("file-x", "x.txt", CAROL, parent="fold-c")
        box_api.collaborate("fold-c", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.items.pop("file-x")                                      # gone with no event; every ask of it fails
        box_api.fail("GET", "/2.0/files/file-x", 503, times=100_000)
        asked = count_asks(checkpoints)

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert "file-x" in db.records and "file-x" not in unlinked      # spared, unread
        assert MARKER not in checkpoints.kv
        box_api.set_status(CAROL, "inactive")
        await connector.run_sync()
        assert asked == [CONNECTOR_ID], "hiding an owner with a record spared unread asks for a full sync"
        box_api.set_status(CAROL, "active")
        box_api.faults.clear()
        await platform_full_sync_unlinking(connector, checkpoints, db)   # nothing spared: noted
        assert checkpoints.kv.get(MARKER, {}).get("complete") is True

    async def test_an_incomplete_platform_run_notes_nothing_and_asks_nothing(self, box_api, db, checkpoints) -> None:
        add(box_api, db, ALICE)
        add(box_api, db, "u-gone", status="inactive", pipeshub=False)
        box_api.add_folder("fold-a", "A", ALICE)
        box_api.add_file("file-a", "a.txt", ALICE, parent="fold-a")
        asked = count_asks(checkpoints)
        connector = await ready_connector(db, checkpoints)
        box_api.fail("GET", "/2.0/folders/fold-a/items", 503, times=100, as_user=ALICE)

        graph, _ = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert MARKER not in checkpoints.kv and asked == []
        box_api.faults.clear()
        await platform_full_sync_unlinking(connector, checkpoints, db)   # the platform's own retry, complete
        assert checkpoints.kv.get(MARKER, {}).get("complete") is True and asked == []

    async def test_a_connector_full_sync_that_hides_nobody_notes_nothing(self, box_api, db, checkpoints) -> None:
        # A file shared with everyone of an account that leaves PipesHub, stored as before owners were kept and outside a drive:
        # no PipesHub user's walk lists it, so a connector full sync never sees it.
        add(box_api, db, ALICE)
        add(box_api, db, "u-zed")
        box_api.add_file("file-co", "handbook.pdf", "u-zed")
        share_with_everyone(box_api, "file-co")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-co" in db.readable(EMAIL[ALICE])
        db.records["file-co"] = db.records["file-co"].model_copy(update={"owners": [], "external_record_group_id": None})
        db.active_emails.discard(mail("u-zed"))
        asked = count_asks(checkpoints)
        checkpoints.sync_points.clear()
        await connector.run_sync()                                       # a connector full sync that hides nobody

        assert MARKER not in checkpoints.kv
        box_api.set_status("u-zed", "inactive")                          # not kept available: Box hides it from alice
        await connector.run_sync()
        assert asked == [CONNECTOR_ID], "hiding an owner with the marker not noted asks for a full sync"
        await platform_full_sync_unlinking(connector, checkpoints, db)   # which unlinks what no walk sees
        assert "file-co" not in db.readable(EMAIL[ALICE])
        assert checkpoints.kv.get(MARKER, {}).get("complete") is True

    async def test_records_hiding_cannot_find_are_unlinked_by_the_full_sync_it_asks_for(self, box_api, db, checkpoints) -> None:
        everyone = [ALICE, BOB]
        for user_id in everyone:
            add(box_api, db, user_id)
        box_api.add_folder("fold-s", "Shared", ALICE)
        box_api.add_file("file-s", "spec.md", ALICE, parent="fold-s")
        box_api.collaborate("fold-s", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert checkpoints.kv == CAUGHT_UP, "a connector full sync unlinks nothing, so it proves nothing of the records it did not see"
        # An install that synced before owners were stored: no owner and no drive on these.
        for external_id in ("fold-s", "file-s"):
            db.records[external_id].owners = []
            db.records[external_id].external_record_group_id = None
        box_api.set_status(ALICE, "inactive")

        await connector.run_sync()

        assert db.readable(EMAIL[BOB]) == {"fold-s", "file-s"}          # hiding cannot find them
        assert checkpoints.graph_provider.apps[CONNECTOR_ID] == {ConnectorStateKeys.PENDING_FULL_SYNC: True}
        checkpoints.graph_provider.apps.clear()

        graph, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert sorted(unlinked) == ["file-s", "fold-s"]
        assert over_shares(box_api, db, everyone) == {}
        assert checkpoints.graph_provider.apps == {}                     # the full sync asks for no other
        box_api.set_status(BOB, "inactive")
        await connector.run_sync()
        assert checkpoints.graph_provider.apps == {}                     # noted: hiding needs no more full syncs


class TestCoverage:
    @pytest.mark.parametrize("unread", ["folder listing", "user root"])
    async def test_partial_walk_reports_incomplete_coverage(self, box_api, db, checkpoints, unread) -> None:
        enterprise(box_api, db, ALICE, BOB)
        box_api.add_folder("fold-a", "Plans", ALICE)
        box_api.add_file("file-a", "q3.pdf", ALICE, parent="fold-a")
        box_api.add_file("file-b", "b.txt", BOB)
        connector = await ready_connector(db, checkpoints)
        complete = await platform_full_sync(connector, checkpoints)
        assert connector.full_sync_coverage().complete is True
        assert complete.unlink_nodes_missed_by_full_sync.await_count == 1

        if unread == "folder listing":
            box_api.fail("GET", "/2.0/folders/fold-a/items", 503, times=100)
        else:
            box_api.fail("GET", f"/2.0/folders/{ROOT_ID}/items", 503, times=100, as_user=BOB)
        partial = await platform_full_sync(connector, checkpoints)

        assert connector.full_sync_coverage().complete is False
        partial.unlink_nodes_missed_by_full_sync.assert_not_awaited()


DILLON = "u-dillon"


def move_into(api: FakeBoxApi, item_id: str, parent: str) -> None:
    """Box moves the item, and everything under it, into ``parent``: moved into another user's folder, all of it is then
    that user's (it takes the owner of the tree it is in)."""
    owner = api.items[parent]["owner"]
    api.items[item_id]["parent"] = parent
    below, grew = {item_id}, True
    while grew:
        more = {i for i, it in api.items.items() if it["parent"] in below} - below
        below |= more
        grew = bool(more)
    for i in below:
        api.items[i]["owner"] = owner


def moved(api: FakeBoxApi, item_id: str, by: str, *, parent: bool = True) -> None:
    """The MOVE event Box logs: only the moved item, owned by its owner after the move and with the folder it is now
    in, and nothing for what is in it. ``parent=False``: a payload that names no folder (a mark an older build stored)."""
    item = api.items[item_id]
    source = {"item_type": item["type"], "item_id": item_id, "item_name": item["name"],
              "owned_by": {"type": "user", "id": item["owner"]}}
    if parent:
        source["parent"] = {"type": "folder", "id": item["parent"] or "0"}
    api.add_event(
        "MOVE",
        source,
        created_by={"type": "user", "id": by, "login": api.users[by]["login"]},
    )


def deactivated(api: FakeBoxApi, user_id: str, *, keep: bool = False) -> None:
    """The account is made inactive, and Box logs EDIT_USER for it."""
    api.set_status(user_id, "inactive", keep_available=keep)
    user = api.users[user_id]
    api.add_event("EDIT_USER", {"type": "user", "id": user_id, "login": user["login"], "name": user["name"]})


class TestMovesIntoAnInactiveOwnersFolder:
    """An item moved into a folder of an owner who cannot sign in takes that owner: Box then hides it from everyone
    unless the owner's content is kept available, and then only that folder's collaborators see it. The connector
    cannot act as that owner, so what it stored of the item, and the access it had where it was, must not stay."""

    @staticmethod
    def world(api: FakeBoxApi, db: FakeBoxRecordsDb, *, dillon: str = "inactive", keep: bool = False) -> list[str]:
        """alice shares her folder Q4 with bob; dillon's folder Board is shared with carol. Everyone is a PipesHub user."""
        for user_id in (ALICE, BOB, CAROL):
            add(api, db, user_id)
        add(api, db, DILLON, status=dillon, keep=keep)
        api.add_folder("fold-q", "Q4", ALICE)
        api.collaborate("fold-q", BOB)
        api.add_file("file-r", "report.pdf", ALICE, parent="fold-q")
        api.add_folder("fold-board", "Board", DILLON)
        api.add_folder("fold-contracts", "Contracts", DILLON, parent="fold-board")
        api.collaborate("fold-board", CAROL, role="editor")
        return [ALICE, BOB, CAROL, DILLON]

    async def test_a_file_moved_into_a_hidden_owners_folder_is_read_by_nobody(self, box_api, db, checkpoints) -> None:
        everyone = self.world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-q", "file-r"} <= db.readable(EMAIL[BOB])
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)

        await connector.run_sync()

        assert box_reads(box_api, BOB) == {"fold-q"}                    # as Box shows it: hidden from everyone
        assert "file-r" not in db.readable(EMAIL[BOB]) | db.readable(EMAIL[ALICE])
        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}
        # Kept stored, as the rest of a hidden owner's content is, so it comes back as the same record.
        record_id = db.records["file-r"].id
        assert db.live("file-r")
        box_api.set_status(DILLON, "active")
        await connector.run_sync()
        assert db.records["file-r"].id == record_id
        assert "file-r" in db.readable(EMAIL[CAROL])
        assert over_shares(box_api, db, everyone) == {}

    async def test_a_folder_moved_into_a_hidden_owners_folder_takes_everything_in_it_out_of_reach(
        self, box_api, db, checkpoints,
    ) -> None:
        """Box logs the move of the folder alone; what is in it, shared with others on its own, moves and hides with it."""
        everyone = self.world(box_api, db)
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-s1", "a.txt", ALICE, parent="fold-sub")
        box_api.collaborate("file-s1", CAROL)
        box_api.add_folder("fold-deep", "Old", ALICE, parent="fold-sub")
        box_api.add_file("file-s2", "b.txt", ALICE, parent="fold-deep")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert {"fold-sub", "file-s1", "fold-deep", "file-s2"} <= db.readable(EMAIL[BOB])
        assert "file-s1" in db.readable(EMAIL[CAROL])
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", ALICE)

        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}

    async def test_a_move_and_the_owner_made_inactive_in_the_same_run_hide_the_moved_file(
        self, box_api, db, checkpoints,
    ) -> None:
        """dillon is active at the full sync, so his folder is stored and carol reads it. Then a file is moved into it and
        dillon is made inactive, both read by the same incremental run."""
        everyone = self.world(box_api, db, dillon="active")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "fold-board" in db.readable(EMAIL[CAROL])
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)
        deactivated(box_api, DILLON)

        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}

    async def test_a_file_moved_while_its_new_owner_was_active_is_hidden_when_the_owner_is_made_inactive(
        self, box_api, db, checkpoints,
    ) -> None:
        """The move is read while dillon is active, so the file is stored as his; a later run reads him made inactive."""
        everyone = self.world(box_api, db, dillon="active")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)
        await connector.run_sync()
        assert "file-r" in db.readable(EMAIL[CAROL]) and "file-r" not in db.readable(EMAIL[BOB])
        deactivated(box_api, DILLON)

        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}

    @pytest.mark.parametrize("what", ["file", "folder"])
    async def test_an_item_moved_out_of_a_hidden_owners_folder_is_read_again(self, box_api, db, checkpoints, what) -> None:
        """What a hidden owner held is moved into alice's shared folder: it is alice's now, and bob reads it again."""
        everyone = self.world(box_api, db)
        if what == "file":
            box_api.add_file("file-h", "minutes.txt", DILLON, parent="fold-contracts")
            moving = "file-h"
        else:
            box_api.add_folder("fold-h", "Minutes", DILLON, parent="fold-board")
            box_api.add_file("file-h", "minutes.txt", DILLON, parent="fold-h")
            moving = "fold-h"
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-h" not in db.readable(EMAIL[BOB]) | db.readable(EMAIL[CAROL])
        move_into(box_api, moving, "fold-q")
        moved(box_api, moving, ALICE)

        await connector.run_sync()

        assert "file-h" in db.readable(EMAIL[BOB])
        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}

    async def test_a_file_moved_into_a_kept_owners_folder_is_read_by_nobody_from_where_it_was(
        self, box_api, db, checkpoints,
    ) -> None:
        """dillon's content is kept available, so carol, who collaborates on his folder, reads the moved file in Box, and
        nobody else does. The run cannot act as dillon and no stored reader of the file reads it now, so nobody from its
        old folder keeps it; carol's read comes with the next full sync, as the folder's collaborators' walks read it."""
        everyone = self.world(box_api, db, keep=True)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "fold-board" in db.readable(EMAIL[CAROL])
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)

        await connector.run_sync()

        assert box_reads(box_api, CAROL) >= {"file-r"} and "file-r" not in box_reads(box_api, BOB)
        assert over_shares(box_api, db, everyone) == {}
        await platform_full_sync_unlinking(connector, checkpoints, db)
        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}

    async def test_a_file_moved_into_a_kept_owners_folder_keeps_only_its_own_collaborators(
        self, box_api, db, checkpoints,
    ) -> None:
        """As above, but bob also collaborates on the file itself, so he still reads it in Box and the run reads it as him.
        It is written from that read away from its old folder and alice's drive: erin, who reads that folder, and alice
        lose it."""
        everyone = [*self.world(box_api, db, keep=True), "u-erin"]
        add(box_api, db, "u-erin")
        box_api.collaborate("fold-q", "u-erin")
        box_api.collaborate("file-r", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-r" in db.readable(mail("u-erin"))
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)

        await connector.run_sync()

        assert {u for u in everyone if "file-r" in box_reads(box_api, u)} == {BOB, CAROL}
        assert "file-r" in db.readable(EMAIL[BOB])
        assert over_shares(box_api, db, everyone) == {}
        await platform_full_sync_unlinking(connector, checkpoints, db)
        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}

    async def test_a_move_inside_a_hidden_owners_tree_keeps_what_is_stored_for_the_owners_return(
        self, box_api, db, checkpoints,
    ) -> None:
        """dillon, outside PipesHub, owns a file carol reads through his folder. Hidden while he is inactive, the file is
        moved within his own tree: it is still his content, kept as stored, and carol reads it again when he returns."""
        everyone = self.world(box_api, db, dillon="active")
        db.active_emails.discard(mail(DILLON))
        box_api.add_file("file-m", "minutes.txt", DILLON, parent="fold-board")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-m" in db.readable(EMAIL[CAROL])
        box_api.set_status(DILLON, "inactive")
        await connector.run_sync()
        assert "file-m" not in db.readable(EMAIL[CAROL])
        move_into(box_api, "file-m", "fold-contracts")
        moved(box_api, "file-m", CAROL)
        await connector.run_sync()
        assert "file-m" in db.records

        box_api.set_status(DILLON, "active")
        await connector.run_sync()

        assert "file-m" in db.readable(EMAIL[CAROL])
        assert over_shares(box_api, db, everyone) == {}
        assert under_shares(box_api, db, everyone) == {}

    async def test_a_moved_file_whose_collaborators_cannot_be_read_now_stays_until_they_are(
        self, box_api, db, checkpoints,
    ) -> None:
        """bob reads the file moved into the kept owner's folder, but its collaborators cannot be listed now: it stays
        stored with its own grants and without where it was, and the next run that lists them writes it."""
        everyone = [*self.world(box_api, db, keep=True), "u-erin"]
        add(box_api, db, "u-erin")
        box_api.collaborate("fold-q", "u-erin")
        box_api.collaborate("file-r", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)
        box_api.fail("GET", "/2.0/files/file-r/collaborations", 503, times=100, as_user=BOB)

        await connector.run_sync()

        assert "file-r" in db.records and db.live("file-r")
        assert "file-r" in db.readable(EMAIL[BOB])
        assert over_shares(box_api, db, everyone) == {}
        box_api.faults.clear()
        await connector.run_sync()
        assert "file-r" in db.readable(EMAIL[BOB])
        assert over_shares(box_api, db, everyone) == {}

    @pytest.mark.parametrize("by_owner", [False, True], ids=["an admin's move", "the owner's move, then he leaves"])
    async def test_a_child_shared_on_its_own_stays_with_its_collaborator_when_its_folder_moves_into_a_kept_tree(
        self, box_api, db, checkpoints, by_owner,
    ) -> None:
        """frank collaborates on a.txt alone, inside alice's Drafts under Q4. Drafts moves into dillon's Board, whose
        content is kept available while he is inactive: Box still shows a.txt to frank (and all of Drafts to carol). The
        move is an admin's, or dillon's own while he edits Q4, read after he is made inactive."""
        everyone = [*self.world(box_api, db, dillon="active" if by_owner else "inactive", keep=True), "u-erin", "u-frank"]
        for user_id in ("u-erin", "u-frank"):
            add(box_api, db, user_id)
        box_api.collaborate("fold-q", "u-erin")
        if by_owner:
            box_api.collaborate("fold-q", DILLON, role="editor")
        box_api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        box_api.add_file("file-s1", "a.txt", ALICE, parent="fold-sub")
        box_api.add_folder("fold-deep", "Old", ALICE, parent="fold-sub")
        box_api.add_file("file-s2", "b.txt", ALICE, parent="fold-deep")
        box_api.collaborate("file-s1", "u-frank")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", DILLON if by_owner else ALICE)
        if by_owner:
            deactivated(box_api, DILLON, keep=True)

        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert "file-s1" in db.readable(mail("u-frank"))
        assert {"fold-sub", "file-s1", "fold-deep", "file-s2"} <= set(db.records)

    async def test_a_kept_file_keeps_its_own_collaborator_past_the_grantee_cap(self, box_api, db, checkpoints, monkeypatch) -> None:
        """Q4 has ten more collaborators whose Box ids sort before zed's, and a run asks ten of a record's grantees at most
        here, in Box-id order. zed collaborates on report.pdf itself and still reads it in dillon's kept Contracts."""
        monkeypatch.setattr("app.connectors.sources.box.connector.MOVED_GRANTEES", 10)
        crowd = [f"u-{n}" for n in range(10)]
        everyone = [*self.world(box_api, db, keep=True), *crowd, "u-zed"]
        for user_id in [*crowd, "u-zed"]:
            add(box_api, db, user_id)
        for user_id in crowd:
            box_api.collaborate("fold-q", user_id)
        box_api.collaborate("file-r", "u-zed")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)

        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert "file-r" in db.readable(mail("u-zed"))

    @pytest.mark.parametrize("status", [404, 403])
    async def test_a_kept_file_keeps_its_own_collaborator_after_one_odd_answer(
        self, box_api, db, checkpoints, status,
    ) -> None:
        """bob collaborates on report.pdf itself. Box answers his read of it once with a 404 (or a 403), then normally:
        two runs later he still reads it, as in Box."""
        everyone = [*self.world(box_api, db, keep=True), "u-erin"]
        add(box_api, db, "u-erin")
        box_api.collaborate("fold-q", "u-erin")
        box_api.collaborate("file-r", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)
        box_api.fail("GET", "/2.0/files/file-r", status, times=1, as_user=BOB,
                     code="not_found" if status == 404 else "access_denied_insufficient_permissions")

        await connector.run_sync()
        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert "file-r" in db.readable(EMAIL[BOB])

    async def test_a_kept_file_whose_collaborators_box_will_not_list_keeps_no_old_access(
        self, box_api, db, checkpoints,
    ) -> None:
        """bob previews report.pdf itself and reads it in dillon's kept Contracts, but Box answers 403 when the run lists
        its collaborators as him, a settled answer: alice and erin, who read it only through Q4 and alice's drive, lose
        it, and bob keeps it."""
        everyone = [*self.world(box_api, db, keep=True), "u-erin"]
        add(box_api, db, "u-erin")
        box_api.collaborate("fold-q", "u-erin")
        box_api.collaborate("file-r", BOB, role="previewer")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)
        box_api.fail("GET", "/2.0/files/file-r/collaborations", 403, times=100, as_user=BOB,
                     code="access_denied_insufficient_permissions")

        await connector.run_sync()
        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert "file-r" in db.readable(EMAIL[BOB])
        # Read again once, then settled: Box gives the same answer every time, so nothing is left to retry.
        marks = checkpoints.kv.get(f"/services/connectors/{CONNECTOR_ID}/box/marks") or {}
        assert "file-r" not in {m["id"] for m in marks.get("marks") or []}

    @pytest.mark.parametrize(
        "owner", ["an external user", "refused As-User", "external, bob reads it", "external, As-User answered 403"],
    )
    async def test_a_file_moved_into_the_folder_of_an_owner_the_app_cannot_act_as_keeps_no_old_access(
        self, box_api, db, checkpoints, owner,
    ) -> None:
        """The new owner cannot be acted as for a reason other than his status: xavier is an external user (not a managed
        user, As-User refused with a 401) and moves report.pdf from Q4, which he edits, into his folder Mine; or
        dillon is active but Box refuses As-User for him after the full sync. alice and erin read it no more; carol, who
        edits dillon's Board, reads it under Contracts."""
        everyone = [*self.world(box_api, db, dillon="active"), "u-erin"]
        add(box_api, db, "u-erin")
        box_api.collaborate("fold-q", "u-erin")
        if owner == "refused As-User":
            target, mover = "fold-contracts", ALICE
        else:
            box_api.add_user("u-xavier", "xavier@partner.test", "Xavier")
            box_api.external_users.add("u-xavier")
            if owner == "external, As-User answered 403":
                box_api.fail("GET", "/2.0/files/file-r", 403, times=100, as_user="u-xavier",
                             code="access_denied_insufficient_permissions")
            else:
                box_api.refuse_as_user.add("u-xavier")
            box_api.collaborate("fold-q", "u-xavier", role="editor")
            box_api.add_folder("fold-x", "Mine", "u-xavier")
            if owner == "external, bob reads it":
                box_api.collaborate("fold-x", BOB)
            target, mover = "fold-x", "u-xavier"
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        if owner == "refused As-User":
            box_api.refuse_as_user.add(DILLON)
        move_into(box_api, "file-r", target)
        moved(box_api, "file-r", mover)

        await connector.run_sync()
        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        if owner == "external, bob reads it":
            assert "file-r" in db.readable(EMAIL[BOB])               # under Mine, which he reads
        if owner == "refused As-User":
            assert "file-r" in db.readable(EMAIL[CAROL])             # under Contracts, in Board, which she edits

    async def test_a_kept_file_nobody_read_after_its_move_is_read_again_once(self, box_api, db, checkpoints) -> None:
        """bob collaborates on report.pdf itself, and Box answers his read of it once with a 404 after its move into
        dillon's kept Contracts. It leaves Q4 at once with bob's own grant, which is not known to be right, so the move
        is read again the next run, as bob, and then settled."""
        everyone = [*self.world(box_api, db, keep=True), "u-erin"]
        add(box_api, db, "u-erin")
        box_api.collaborate("fold-q", "u-erin")
        box_api.collaborate("file-r", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)
        box_api.fail("GET", "/2.0/files/file-r", 404, times=1, as_user=BOB, code="not_found")
        key = f"/services/connectors/{CONNECTOR_ID}/box/marks"

        await connector.run_sync()
        assert over_shares(box_api, db, everyone) == {}
        assert "file-r" in {m["id"] for m in (checkpoints.kv.get(key) or {}).get("marks") or []}
        reads = len(box_api.calls("GET", "/2.0/files/file-r"))
        await connector.run_sync()

        assert len(box_api.calls("GET", "/2.0/files/file-r")) > reads
        assert "file-r" not in {m["id"] for m in (checkpoints.kv.get(key) or {}).get("marks") or []}
        assert "file-r" in db.readable(EMAIL[BOB])
        assert over_shares(box_api, db, everyone) == {}

    async def test_an_odd_answer_on_a_change_that_is_not_a_move_leaves_a_kept_item_where_it_is_stored(
        self, box_api, db, checkpoints,
    ) -> None:
        """dillon's content is kept available, and carol reads his minutes through Board. An admin renames the file, and
        Box answers carol's read of it once with a 404: nothing says it left Board, so it stays there for her."""
        everyone = self.world(box_api, db, keep=True)
        box_api.add_file("file-k", "minutes.txt", DILLON, parent="fold-contracts")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-k" in db.readable(EMAIL[CAROL])
        box_api.items["file-k"]["name"] = "minutes-v2.txt"
        box_api.add_event(
            "RENAME",
            {"item_type": "file", "item_id": "file-k", "item_name": "minutes-v2.txt",
             "owned_by": {"type": "user", "id": DILLON}},
            created_by={"type": "user", "id": ALICE, "login": box_api.users[ALICE]["login"]},
        )
        box_api.fail("GET", "/2.0/files/file-k", 404, times=1, as_user=CAROL, code="not_found")

        await connector.run_sync()

        assert db.records["file-k"].parent_external_record_id == "fold-contracts"
        assert "file-k" in db.readable(EMAIL[CAROL])
        assert over_shares(box_api, db, everyone) == {}

    @staticmethod
    def drafts(api: FakeBoxApi, db: FakeBoxRecordsDb, *, levels: int = 0) -> str:
        """alice's Drafts in Q4 holds a.txt, which frank collaborates on alone, under ``levels`` nested folders. The
        file's id."""
        add(api, db, "u-frank")
        api.add_folder("fold-sub", "Drafts", ALICE, parent="fold-q")
        parent = "fold-sub"
        for n in range(levels):
            api.add_folder(f"fold-n{n}", f"Level {n}", ALICE, parent=parent)
            parent = f"fold-n{n}"
        api.add_file("file-s1", "a.txt", ALICE, parent=parent)
        api.collaborate("file-s1", "u-frank")
        return "file-s1"

    @staticmethod
    def marks(checkpoints: Any) -> set[str]:  # noqa: ANN401
        stored = checkpoints.kv.get(f"/services/connectors/{CONNECTOR_ID}/box/marks") or {}
        return {m["id"] for m in stored.get("marks") or []}

    async def test_a_file_deeper_than_the_detach_reads_is_read_by_nobody(self, box_api, db, checkpoints) -> None:
        """alice's Drafts holds 64 nested folders and, at the bottom, a.txt, which frank collaborates on. Drafts moves into
        hidden dillon's Board: Box shows none of it to anyone, however deep."""
        everyone = [*self.world(box_api, db), "u-frank"]
        self.drafts(box_api, db, levels=64)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-s1" in db.readable(mail("u-frank"))
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", ALICE)

        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert "fold-sub" not in self.marks(checkpoints)

    @pytest.mark.parametrize("keep", [False, True], ids=["hidden", "kept"])
    async def test_a_folder_257_levels_deep_moved_into_an_inactive_owners_folder_leaves_nothing_readable_below(
        self, box_api, db, checkpoints, keep: bool,
    ) -> None:
        """alice's Drafts holds 257 nested folders and, at the bottom, a.txt (frank collaborates on it); the walk stores
        all of it. Drafts moves into dillon's Board. Hidden, Box shows a.txt to nobody; kept, to frank only. Everything
        stored under Drafts goes with it, however deep, in that run and every run after."""
        everyone = [*self.world(box_api, db, keep=keep), "u-frank"]
        self.drafts(box_api, db, levels=257)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        assert "file-s1" in db.readable(mail("u-frank"))
        assert db.records["file-s1"].parent_external_record_id == "fold-n256"
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", ALICE)

        for _ in range(3):
            await connector.run_sync()
            assert over_shares(box_api, db, everyone) == {}
        # Kept, Board is stored and names no drive, as dillon was never synced, and so does what is in it.
        assert {db.records[i].external_record_group_id for i in ("fold-n256", "file-s1")} == {None if keep else DILLON}

    @staticmethod
    def reactivated(api: FakeBoxApi, user_id: str) -> None:
        """The account is made active again, and Box logs EDIT_USER for it."""
        api.set_status(user_id, "active")
        user = api.users[user_id]
        api.add_event("EDIT_USER", {"type": "user", "id": user_id, "login": user["login"], "name": user["name"]})

    @pytest.mark.parametrize("gil, names_folder", [
        ("inactive", True), ("inactive", False), ("active", True),
    ], ids=["gil hidden", "gil hidden, the move names no folder", "gil active"])
    async def test_a_detached_file_whose_folder_moves_on_is_not_given_back_to_its_first_owner(
        self, box_api, db, checkpoints, gil: str, names_folder: bool,
    ) -> None:
        """dillon is active at the full sync (his drive is stored), then made inactive, content hidden. a.txt moves into
        his Contracts and is detached. Then Contracts moves into gil's folder, so Box makes a.txt gil's, and dillon is
        made active again. Box: with gil inactive nobody reads a.txt, dillon neither; with gil active, gil reads it, and
        frank through his own collaboration. A move that names no folder leaves a.txt at the top of dillon's drive: his
        return then must not hand it back to him with his drive."""
        everyone = [*self.world(box_api, db, dillon="active"), "u-frank", "u-gil"]
        self.drafts(box_api, db, levels=1)
        add(box_api, db, "u-gil", status=gil)
        box_api.add_folder("fold-gil", "Gil's", "u-gil")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        deactivated(box_api, DILLON)
        await connector.run_sync()
        move_into(box_api, "file-s1", "fold-contracts")
        moved(box_api, "file-s1", ALICE, parent=names_folder)
        await connector.run_sync()
        steps = [over_shares(box_api, db, everyone)]
        if names_folder:
            assert db.records["file-s1"].parent_external_record_id == "fold-contracts"

        move_into(box_api, "fold-contracts", "fold-gil")
        moved(box_api, "fold-contracts", CAROL)
        await connector.run_sync()
        steps.append(over_shares(box_api, db, everyone))
        self.reactivated(box_api, DILLON)
        await connector.run_sync()
        await connector.run_sync()
        steps.append(over_shares(box_api, db, everyone))

        assert steps == [{}, {}, {}]
        assert "file-s1" not in db.readable(mail(DILLON))

    @pytest.mark.parametrize("case", ["hidden", "kept", "hidden, a run between the moves"])
    async def test_a_file_moved_into_a_folder_that_moves_on_into_an_inactive_owners_folder_keeps_no_old_reader(
        self, box_api, db, checkpoints, case: str,
    ) -> None:
        """dillon is inactive (content hidden, or kept). a.txt moves into carol's own folder Carol's, and Carol's then
        moves into dillon's Board, both before the next run (or with a run between). Box logs a.txt's MOVE owned by carol
        and Carol's MOVE owned by dillon. Box: hidden, nobody reads a.txt; kept, carol (who edits Board) and frank (his
        own collaboration) read it, and alice and bob do not."""
        everyone = [*self.world(box_api, db, keep=case == "kept"), "u-frank"]
        self.drafts(box_api, db, levels=1)
        box_api.add_folder("fold-carol", "Carol's", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-s1", "fold-carol")
        moved(box_api, "file-s1", ALICE)
        if case.endswith("between the moves"):
            await connector.run_sync()
        move_into(box_api, "fold-carol", "fold-board")
        moved(box_api, "fold-carol", CAROL)

        await connector.run_sync()
        first = over_shares(box_api, db, everyone)
        await connector.run_sync()

        assert first == over_shares(box_api, db, everyone) == {}
        assert "file-s1" not in db.readable(EMAIL[ALICE])
        # Stored under the folder its move names, so it went with that folder.
        assert db.records["file-s1"].parent_external_record_id == "fold-carol"

    async def test_a_folder_moved_into_a_new_folder_that_moves_on_keeps_nothing_readable_until_it_is_placed(
        self, box_api, db, checkpoints,
    ) -> None:
        """dillon is inactive, content hidden. After the full sync carol makes a folder New, Drafts (Level 0 > a.txt,
        frank on a.txt) moves into it, and New moves into dillon's Board, all before the next run. The graph never held
        New, and nobody can read Drafts now: Box shows none of it to anyone. Drafts leaves Q4 and inherits nothing, with no
        grant on anything under it, and its move is read again each run until a walk or a read places it."""
        everyone = [*self.world(box_api, db), "u-frank"]
        self.drafts(box_api, db, levels=1)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.add_folder("fold-new", "New", CAROL)
        move_into(box_api, "fold-sub", "fold-new")
        moved(box_api, "fold-sub", ALICE)
        move_into(box_api, "fold-new", "fold-board")
        moved(box_api, "fold-new", CAROL)

        for _ in range(2):
            await connector.run_sync()
            assert over_shares(box_api, db, everyone) == {}
            assert "fold-sub" in self.marks(checkpoints)
        assert db.live("fold-sub") and db.records["fold-sub"].parent_external_record_id is None

    async def test_a_file_moved_twice_before_the_run_is_stored_under_the_folder_the_later_move_names(
        self, box_api, db, checkpoints,
    ) -> None:
        """dillon is active at the full sync, then made inactive, content hidden. a.txt moves into carol's folder, then
        on into dillon's Contracts, before the next run. Box: nobody reads it. It is stored under Contracts, the folder
        the later move names, so a later move of Contracts takes it along."""
        everyone = [*self.world(box_api, db, dillon="active"), "u-frank"]
        self.drafts(box_api, db, levels=1)
        box_api.add_folder("fold-carol", "Carol's", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        deactivated(box_api, DILLON)
        await connector.run_sync()
        move_into(box_api, "file-s1", "fold-carol")
        moved(box_api, "file-s1", ALICE)
        move_into(box_api, "file-s1", "fold-contracts")
        moved(box_api, "file-s1", CAROL)

        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert db.records["file-s1"].parent_external_record_id == "fold-contracts"

    async def test_a_file_detached_at_the_top_of_a_drive_is_put_under_the_folder_a_later_move_names(
        self, box_api, db, checkpoints,
    ) -> None:
        """dillon is active at the full sync, then made inactive, content hidden. a.txt moves into his Board by a move
        that names no folder, and is detached at the top of his drive. A later move puts it into Contracts, in the same
        drive: it is stored under Contracts, and goes with Contracts when Contracts moves into gil's folder."""
        everyone = [*self.world(box_api, db, dillon="active"), "u-frank", "u-gil"]
        self.drafts(box_api, db, levels=1)
        add(box_api, db, "u-gil", status="inactive")
        box_api.add_folder("fold-gil", "Gil's", "u-gil")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        deactivated(box_api, DILLON)
        await connector.run_sync()
        move_into(box_api, "file-s1", "fold-board")
        moved(box_api, "file-s1", ALICE, parent=False)
        await connector.run_sync()
        assert db.records["file-s1"].parent_external_record_id is None
        move_into(box_api, "file-s1", "fold-contracts")
        moved(box_api, "file-s1", CAROL)
        await connector.run_sync()
        assert db.records["file-s1"].parent_external_record_id == "fold-contracts"

        move_into(box_api, "fold-contracts", "fold-gil")
        moved(box_api, "fold-contracts", CAROL)
        await connector.run_sync()

        assert over_shares(box_api, db, everyone) == {}
        assert db.records["file-s1"].external_record_group_id == "u-gil"

    async def test_a_file_whose_folder_moves_on_to_an_owner_the_app_can_act_as_reaches_them_in_that_run(
        self, box_api, db, checkpoints,
    ) -> None:
        """a.txt (frank on it) moves into carol's folder, and that folder moves on into bob's folder, before the next
        run. Box: a.txt is bob's; bob and frank read it. frank's own read says who may read it, and its move where it is:
        under carol's folder, which takes it to bob's drive in the same run."""
        everyone = [*self.world(box_api, db), "u-frank"]
        self.drafts(box_api, db, levels=1)
        box_api.add_folder("fold-carol", "Carol's", CAROL)
        box_api.add_folder("fold-bob", "Bob's", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-s1", "fold-carol")
        moved(box_api, "file-s1", ALICE)
        move_into(box_api, "fold-carol", "fold-bob")
        moved(box_api, "fold-carol", CAROL)

        for _ in range(2):
            await connector.run_sync()

            assert over_shares(box_api, db, everyone) == {} and under_shares(box_api, db, everyone) == {}
            stored = db.records["file-s1"]
            assert (stored.external_record_group_id, stored.parent_external_record_id) == (BOB, "fold-carol")

    @pytest.mark.parametrize("keep", [True, False], ids=["kept", "hidden"])
    async def test_a_file_with_no_collaboration_of_its_own_moved_via_a_folder_that_moves_on_keeps_no_old_reader(
        self, box_api, db, checkpoints, keep: bool,
    ) -> None:
        """dillon is inactive (content kept, or hidden). report.pdf, which only Q4's collaborators read, moves into bob's
        own folder Bob's, and Bob's then moves into dillon's Board, both before the next run. Box: kept, carol (who edits
        Board) reads Bob's and report.pdf, and nobody else does; hidden, nobody reads either."""
        everyone = self.world(box_api, db, keep=keep)
        box_api.add_folder("fold-bob", "Bob's", BOB)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-r", "fold-bob")
        moved(box_api, "file-r", ALICE)
        move_into(box_api, "fold-bob", "fold-board")
        moved(box_api, "fold-bob", BOB)

        await connector.run_sync()
        first = over_shares(box_api, db, everyone)
        await connector.run_sync()

        assert first == over_shares(box_api, db, everyone) == {}

    async def test_a_kept_folder_detach_is_read_again_once_and_then_settles(self, box_api, db, checkpoints) -> None:
        """Drafts (frank on a.txt) is moved into kept dillon's Board and detached: read again the next run, then the mark
        is gone and later runs read nothing more of it."""
        everyone = [*self.world(box_api, db, keep=True), "u-frank"]
        self.drafts(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "fold-sub", "fold-board")
        moved(box_api, "fold-sub", ALICE)
        reads, left = [], []
        for _ in range(4):
            await connector.run_sync()
            reads.append(len(box_api.calls("GET", "/2.0/folders/fold-sub")))
            left.append("fold-sub" in self.marks(checkpoints))

        assert left == [True, False, False, False]
        assert reads[1] > reads[0] and reads[2] == reads[3]
        assert over_shares(box_api, db, everyone) == {}
        assert "file-s1" in db.readable(mail("u-frank"))

    async def test_a_move_then_a_rename_in_one_page_still_detaches(self, box_api, db, checkpoints) -> None:
        """report.pdf is moved into hidden dillon's Contracts, then renamed by an admin, both in one page of events: the
        mark merges both, and Box shows the file to nobody."""
        everyone = self.world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        move_into(box_api, "file-r", "fold-contracts")
        moved(box_api, "file-r", ALICE)
        box_api.items["file-r"]["name"] = "report-v2.pdf"
        box_api.add_event(
            "RENAME",
            {"item_type": "file", "item_id": "file-r", "item_name": "report-v2.pdf",
             "owned_by": {"type": "user", "id": DILLON}},
            created_by={"type": "user", "id": ALICE, "login": box_api.users[ALICE]["login"]},
        )

        await connector.run_sync()

        assert "file-r" not in db.readable(EMAIL[BOB]) | db.readable(EMAIL[ALICE])
        assert over_shares(box_api, db, everyone) == {}
