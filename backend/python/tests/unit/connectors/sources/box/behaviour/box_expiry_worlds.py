"""What the share end-date tests share: Alice's tree, the clock end dates are read against, the events Box logs for a
date set or moved, and readers of what the schedule and the marks hold.

Box removes a collaboration at its ``expires_at`` ("At this date, the collaboration will be automatically removed from
the item": https://developer.box.com/reference/post-collaborations/) and logs no event then. Its admin events have
``COLLABORATION_EXPIRATION`` ("Set collaborator expiration") and ``UPDATE_COLLABORATION_EXPIRATION`` ("Extend
collaborator expiration") for a date set or moved:
https://developer.box.com/guides/events/enterprise-events/for-enterprise/
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from box_behaviour_fakes import (
    CONNECTOR_ID,
    ROOT_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    FakeConfigService,
    ccg_config,
    ready_connector,
)

from app.connectors.core.base.connector.failure_notices import (
    INCOMPLETE,
    ReconnectRequiredError,
    SyncIncompleteError,
)
from app.connectors.sources.box import expiry
from app.connectors.sources.box.state import OwedWalk

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.sources.box.connector import BoxConnector

ALICE, BOB, CAROL, DAN, EVE = "u-alice", "u-bob", "u-carol", "u-dan", "u-eve"
ALICE_EMAIL, BOB_EMAIL, CAROL_EMAIL, DAN_EMAIL = "alice@acme.test", "bob@acme.test", "carol@acme.test", "dan@acme.test"
PROJECT = {"f-proj", "doc-in", "f-sub", "doc-deep"}
MARKS = f"/services/connectors/{CONNECTOR_ID}/box/marks"
EXPIRIES = f"/services/connectors/{CONNECTOR_ID}/{expiry.EXPIRY_KEY}/"
# What ``run`` answers for a run that could not read or write the end dates: it ends partial once the rest of it is done.
FAULTED_RUN = "partial"


class Clock:
    """The connector's clock for end dates (``expiry.utc_now``); the event-stream cursor keeps real time."""

    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def utc_now(self) -> datetime:
        return self.now


def seed(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """Alice's Project folder (a file, and a sub-folder with a file), a file at her root, and a Team folder; Carol in
    Engineering, Bob in Operations."""
    for user_id, email, name in ((ALICE, ALICE_EMAIL, "Alice"), (BOB, BOB_EMAIL, "Bob"), (CAROL, CAROL_EMAIL, "Carol"),
                                 (DAN, DAN_EMAIL, "Dan")):
        api.add_user(user_id, email, name)
        db.active_emails.add(email)
    api.add_group("g-eng", "Engineering", (CAROL,))
    api.add_group("g-ops", "Operations", (BOB,))
    api.add_folder("f-proj", "Project", ALICE)
    api.add_file("doc-in", "in.txt", ALICE, parent="f-proj")
    api.add_folder("f-sub", "Sub", ALICE, parent="f-proj")
    api.add_file("doc-deep", "deep.txt", ALICE, parent="f-sub")
    api.add_file("doc-top", "top.txt", ALICE)
    api.add_folder("f-team", "Team", ALICE)
    api.add_file("doc-team", "team.txt", ALICE, parent="f-team")


def mini(api: FakeBoxApi, user_id: str) -> dict[str, Any]:
    return {"type": "user", "id": user_id, "login": api.users[user_id]["login"], "name": api.users[user_id]["name"]}


def files_from_outside(api: FakeBoxApi, *item_ids: str, folder: str | None = None) -> None:
    """Files of Eve's, of another company, as whom the app cannot act; in a ``folder`` of hers when given. Only whom she
    shares one with can open it, so the connector finds it at that person's root."""
    api.resolves_groups = True
    api.add_user(EVE, "eve@other.test", "Eve")
    api.external_users.add(EVE)
    api.refuse_as_user.add(EVE)
    if folder:
        api.add_folder(folder, folder, EVE)
    for item_id in item_ids:
        api.add_file(item_id, f"{item_id}.txt", EVE, parent=folder or ROOT_ID)


def expiry_event(
    api: FakeBoxApi, event_type: str, item_id: str, collab_id: str, grantee_id: str, *, grantee: str = "user",
) -> None:
    """An end date set or moved, as the admin event stream sends a collaboration event (the date is not in it)."""
    kind = api.items[item_id]["type"]
    api.add_event(event_type, {f"{kind}_id": item_id, f"{kind}_name": api.items[item_id]["name"],
                               f"{grantee}_id": grantee_id, "owned_by": mini(api, ALICE)},
                  created_by=mini(api, ALICE), additional_details={"collab_id": collab_id, "role": "Viewer"})


def collab_event(api: FakeBoxApi, event_type: str, item_id: str, collab_id: str, user_id: str) -> None:
    api.add_event(event_type, {"type": "collaboration", "id": collab_id,
                               "item": {"type": api.items[item_id]["type"], "id": item_id},
                               "accessible_by": {"type": "user", "id": user_id, "login": api.users[user_id]["login"]}},
                  created_by=mini(api, ALICE))


def item_reads(api: FakeBoxApi, since: int) -> list[tuple[str, str | None]]:
    """The item reads (details, collaborators, listings) made after the first ``since`` requests, with who made them."""
    return [(r.path, r.as_user) for r in api.requests[since:] if r.path.startswith(("/2.0/files/", "/2.0/folders/"))]


def scheduled(kv: dict[str, Any]) -> dict[str, list[list[Any]]]:
    """What the schedule keeps, item to its end dates, as the connector reads it: an entry it cannot read is none."""
    out: dict[str, list[list[Any]]] = {}
    for key, value in kv.items():
        if key.startswith(EXPIRIES) and isinstance(value, dict) and isinstance(value.get("items"), dict):
            for item, raw in value["items"].items():
                if (entry := expiry.Entry.from_value(raw)) is not None:
                    out[item] = [list(e) for e in entry.expiring]
    return out


def pending(kv: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The marks stored, by key."""
    value = kv.get(MARKS) or {}
    return {f"{m['kind']}:{m['id']}": m for m in value.get("marks") or []}


def position(checkpoints: FakeCheckpointStore) -> str | None:
    """Where the event stream goes on from with no walk owed: v1's cursor, or v2's position while a mark that narrows
    access is pending (``WalkState.save_position``). None while a walk is owed."""
    for key, value in checkpoints.sync_points.items():
        if key.endswith("/records/event_stream_cursor") and value.get("cursor"):
            return str(value["cursor"])
    for key, value in checkpoints.sync_points.items():
        if key.endswith("/records/event_stream_cursor_v2"):
            owed = OwedWalk.from_doc(value)
            if owed.position is not None and not owed.walk_reasons:
                return owed.position.cursor
    return None


def notices(connector: BoxConnector, about: str) -> list[dict[str, Any]]:
    """The owner notices whose title is about ``about``. The connector's ``notify`` is a mock."""
    title = connector._notification_title(about)
    return [c.kwargs for c in connector.notify.await_args_list if c.kwargs.get("title") == title]


def fault_notices(connector: BoxConnector) -> list[dict[str, Any]]:
    """The runs' own notices that say one could not read or write the end dates."""
    return [notice for notice in notices(connector, INCOMPLETE) if "end dates of Box shares" in notice["message"]]


def key_of(item_id: str) -> str:
    return f"{EXPIRIES}{expiry.shard_of(item_id)}"


def two_ids_in_different_shards(prefix: str) -> tuple[str, str]:
    first = f"{prefix}-0"
    for n in range(1, 200):
        other = f"{prefix}-{n}"
        if expiry.shard_of(other) != expiry.shard_of(first):
            return first, other
    raise AssertionError("no two shards")


def ids_in_one_shard(prefix: str, count: int) -> list[str]:
    by_shard: dict[int, list[str]] = {}
    for n in range(2000):
        item = f"{prefix}-{n}"
        by_shard.setdefault(expiry.shard_of(item), []).append(item)
        if len(by_shard[expiry.shard_of(item)]) == count:
            return by_shard[expiry.shard_of(item)]
    raise AssertionError("no shard filled")


def store_of(checkpoints: FakeCheckpointStore) -> FakeConfigService:
    """A config service on the test's KV, which another connector (another process, or a restart) can share."""
    return FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv)


def failing(store: FakeConfigService, method: str, when: Callable[[str], bool], error: Exception) -> dict[str, bool]:
    """``store.<method>`` raises ``error`` for a key ``when`` takes, while the returned switch's "on" is set."""
    real = getattr(store, method)
    switch = {"on": True}

    async def call(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if switch["on"] and when(key):
            raise error
        return await real(key, *args, **kwargs)

    setattr(store, method, call)
    return switch


async def synced(
    api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, *, ends: str = "", **kwargs: Any,  # noqa: ANN401
) -> BoxConnector:
    """A connector after its full sync, which ends as ``ends`` says (``FAULTED_RUN`` when the test's store refuses the
    end dates from the start)."""
    kwargs.setdefault("config_service", store_of(checkpoints))
    connector = await ready_connector(db, checkpoints, **kwargs)
    assert await run(connector) == ends
    return connector


async def run(connector: BoxConnector) -> str:
    """One run, and how it ended: what it raised, by class name, or "partial" when it could not read, or keep, what it needed
    and says so once the rest of it is done, else ''."""
    try:
        await connector.run_sync()
    except (ReconnectRequiredError, SyncIncompleteError) as e:
        return type(e).__name__
    return FAULTED_RUN if connector._run_failures else ""
