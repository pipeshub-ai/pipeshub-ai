"""What Box lets each account read in a fake enterprise, and a full sync as the platform runs one: shared by the walk
tests (``test_box_walk_once_behaviour``, ``test_box_walk_generated_worlds``)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ends_partial,
)

from app.config.constants.arangodb import AppStatus
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.sync_runner import run_sync_task

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

SIGN_IN = {"active", "cannot_delete_edit", "cannot_delete_edit_upload"}
V2_KEY = "/records/event_stream_cursor_v2"
WALK_KEY = f"/services/connectors/{CONNECTOR_ID}/box/walk"
MARKS_KEY = f"/services/connectors/{CONNECTOR_ID}/box/seer_marks"


def mail(user_id: str) -> str:
    return f"{user_id.removeprefix('u-')}@acme.test"


def add(api: FakeBoxApi, db: FakeBoxRecordsDb, user_id: str, *, pipeshub: bool = True, status: str = "active") -> None:
    """A Box account; ``pipeshub`` makes it an active PipesHub user too (a walk discovers only those)."""
    api.add_user(user_id, mail(user_id), user_id.removeprefix("u-").title(), status=status)
    if pipeshub:
        db.active_emails.add(mail(user_id))


def box_reads(api: FakeBoxApi, user_id: str) -> set[str]:
    """What Box lets this account read: its own items and everything under an accepted collaboration that reaches it
    (directly or through a group it is in) and lets it read (an uploader may not), access-only ones included; nothing
    of an inactive owner's that is not kept available, and nothing once it cannot sign in."""
    user = api.users.get(user_id)
    if user is None or user["status"] not in SIGN_IN:
        return set()
    groups = {g for g, members in api.memberships.items() if user_id in members}

    def reaches(node_id: str) -> bool:
        return any(
            c.get("status", "accepted") == "accepted" and c["role"] != "uploader"
            and (c["accessible_by"]["id"] == user_id
                 or (c["accessible_by"]["type"] == "group" and c["accessible_by"]["id"] in groups))
            for c in api.collaborations.get(node_id, [])
        )

    def visible(item_id: str) -> bool:
        item = api.items[item_id]
        if item["owner"] != user_id and api._hidden(item):
            return False
        node: dict[str, Any] | None = item
        while node is not None:
            if node["owner"] == user_id or reaches(node["id"]):
                return True
            node = api.items.get(node["parent"])
        return False

    return {item_id for item_id in api.items if visible(item_id)}


def differences(api: FakeBoxApi, db: FakeBoxRecordsDb, user_ids: list[str]) -> dict[str, dict[str, set[str]]]:
    """Per PipesHub user: what PipesHub lets them read that Box does not (extra), and the other way round (missing)."""
    out: dict[str, dict[str, set[str]]] = {}
    for user_id in user_ids:
        have, want = db.readable(mail(user_id)), box_reads(api, user_id)
        if have != want:
            out[user_id] = {"extra": have - want, "missing": want - have}
    return out


def runner_graph(db: FakeBoxRecordsDb) -> AsyncMock:
    """The graph provider ``run_sync_task`` uses. Its unlink takes every edge of the records the run did not see and
    keeps their nodes, as the Neo4j and ArangoDB providers do (``FakeBoxRecordsDb.unlink``)."""
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"id": CONNECTOR_ID, "status": AppStatus.FULL_SYNCING.value})

    async def unlink(connector_id: str, by_collection: dict[str, set[str]], **_: object) -> tuple[int, bool]:
        seen = by_collection.get("records", set())
        gone = [e for e, r in db.records.items() if r.id not in seen and e not in db.unlinked]
        for external_id in gone:
            db.unlink(external_id)
        # A group node the run did not see loses its member edges, and with them what its members read through it.
        seen_groups = by_collection.get("groups", set())
        for group_id, group in db.user_groups.items():
            if group.id not in seen_groups:
                db.group_members[group_id] = []
        # So does a drive (a record group): the grant of the account it belongs to goes, and with it all that account
        # reads through its drive.
        seen_drives = by_collection.get("recordGroups", set())
        for group_id, group in db.record_groups.items():
            if group.id not in seen_drives:
                db.record_group_permissions[group_id] = []
        return len(gone), True

    graph.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=unlink)
    return graph


def stored_outcome(graph: AsyncMock) -> str:
    """How the platform stored the end of the run it wrote to ``graph`` (``runner_graph``)."""
    key = ConnectorStateKeys.LAST_SYNC_OUTCOME
    [outcome] = [c.args[2][key] for c in graph.update_node.await_args_list if key in c.args[2]]
    return outcome


async def platform_full_sync(connector: BoxConnector, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb) -> AsyncMock:
    """A full sync as the platform runs one: every sync point deleted first, then ``run_sync_task`` and its unlink."""
    checkpoints.sync_points.clear()
    graph = runner_graph(db)
    await run_sync_task(
        connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"), start_status=AppStatus.FULL_SYNCING.value
    )
    return graph


async def platform_full_sync_ends(
    connector: BoxConnector, checkpoints: FakeCheckpointStore, db: FakeBoxRecordsDb, *, partial: bool = False,
) -> AsyncMock:
    """``platform_full_sync``, and how it ends: it read all of Box, or (``partial``) it says that it could not."""
    with ends_partial(connector, partial):
        return await platform_full_sync(connector, checkpoints, db)
