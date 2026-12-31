"""One connector, the stores its delete writes to, and a process that can die at any write.

The real delete request, event handler, delete run and storage-release loop work on it. Every write to the graph, the settings
store, the broker or the stored files is one step, named in ``World.steps``. With ``die_before=n`` the process dies right before
its n-th step: from then on nothing it does lands, what its ``finally`` blocks do included, until ``restart()``. A stop right
after a step is one right before the next.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import NO_CHANGE
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.sync.task_manager import connector_delete_task_manager
from app.connectors.services import (
    connector_delete_request,
    connector_intents,
    conversation_redaction_intents,
    delete_notices,
    event_service,
    paid_results_cleanup,
    storage_release,
)
from app.connectors.sources.localKB.handlers.delete_lease import lease_is_held
from app.core.org_context import for_org, spawn_detached
from app.services.graph_db.conditions import holds
from app.services.messaging.kafka.handlers.entity import _superseded_by_a_newer_toggle
from app.services.notification.notification_service import NotificationService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import pytest

ORG, CONNECTOR, USER = "org-1", "c-1", "u-1"
APPS = CollectionNames.APPS.value
CREDENTIALS = f"/services/connectors/{CONNECTOR}/config"
MINUTE_MS = 60_000
# A signed event older than this is refused by the consumer (``ENVELOPE_MAX_AGE_SECONDS``).
MAX_EVENT_AGE_MS = 15 * MINUTE_MS

logger = logging.getLogger("connector_delete_world")


async def runs_end() -> None:
    """Wait for the connector deletes running in the background."""
    while tasks := connector_delete_task_manager.tasks_with_prefix(""):
        await asyncio.wait(tasks)


class Killed(BaseException):
    """The process is dead. Not an ``Exception``: nothing it runs may handle it."""


class World:
    def __init__(self, *, connector_type: str = "Drive", is_active: bool = True, die_before: int | None = None) -> None:
        self.now = 1_800_000_000_000
        self.app: dict[str, Any] | None = {
            "id": CONNECTOR, "_key": CONNECTOR, "orgId": ORG, "name": "Sales", "type": connector_type, "scope": "team",
            "createdBy": USER, "isActive": is_active, "status": "IDLE", "updatedAtTimestamp": self.now,
            "vectorMembershipBackfilled": True,
        }
        self.links = [ORG]  # the orgs that link the connector
        self.records, self.groups = {"r1", "r2", "r3"}, {"g1"}
        self.stored_files = self.pushed_files = True  # pushed: a Local Repository's own, on the server's disk
        self.values: dict[str, tuple[Any, int | None]] = {CREDENTIALS: ({"token": "secret"}, None)}
        self.queue: list[tuple[str, dict[str, Any], int]] = []
        self.held: set[str] = set()  # event types the consumers have not reached yet
        self.cleanup_events: list[dict[str, Any]] = []
        self.parked = False  # its queued files, as turning the connector off leaves them
        self.told: list[str] = []  # the titles of the notices sent
        self.told_to: list[list[str]] = []  # and who got each
        self.notices: set[str | None] = set()  # the keys they had
        # Failures to come: graph deletes that fail before they remove anything, and ones that stop part way.
        self.refusals = self.part_ways = self.pushed_files_stay = 0
        self.graph_down = False
        self.graph_deletes = 0
        # What a graph delete that got through answers beside ``success``.
        self.answer: dict[str, Any] = {
            "vector_membership_backfilled": True, "connector_name": connector_type, "record_group_ids": ["g1"], "virtual_record_ids": [],
        }
        self.steps: list[str] = []
        self.die_before = die_before
        self.dead = False
        self.graph, self.settings, self.broker, self.files = Graph(self), Settings(self), Broker(self), Files(self)
        self.container = Container(self)

    # -- the process ------------------------------------------------------------------------------------------------------

    def alive(self) -> None:
        if self.dead:
            raise Killed

    async def step(self, name: str, effect: Callable[[], Any]) -> Any:  # noqa: ANN401
        self.alive()
        await asyncio.sleep(0)
        self.alive()
        if self.die_before == len(self.steps) + 1:
            self.dead = True
            raise Killed
        self.steps.append(name)
        return effect()

    async def restart(self) -> None:
        for task in connector_delete_task_manager.tasks_with_prefix(""):
            task.cancel()
        await runs_end()
        self.dead, self.die_before = False, None

    # -- what people and the service do -----------------------------------------------------------------------------------

    async def ask(self, recheck: Callable[[], Awaitable[None]] | None = None) -> bool | None:
        with for_org(ORG, job="test"):
            return await connector_delete_request.request_connector_delete(
                self.graph, self.broker, ORG, CONNECTOR, dict(self.app or {}), config_service=self.settings, actor=USER, logger=logger,
                recheck=recheck,
            )

    async def delete(self) -> None:
        """Asked for, handled and run once, without the storage-release loop."""
        assert await self.ask()
        await self.consume()
        await runs_end()

    async def consume(self) -> None:
        """The sync and the entity consumer, once over their queues. An event stays queued until its handler answered True."""
        self.alive()
        from app.edition_services import EventService

        for entry in list(self.queue):
            topic, message, sent_at = entry
            if message["eventType"] in self.held:
                continue
            if topic == "entity-events":
                self._turn(on=message["eventType"] == "appEnabled", payload=message["payload"])
            elif self.now - sent_at <= MAX_EVENT_AGE_MS:
                service = EventService(logger, self.container, self.graph)

                async def handle(service: EventService = service, message: dict[str, Any] = message) -> bool:
                    with for_org(message["payload"]["orgId"], job="test"):
                        return await service.process_event(message["eventType"], message["payload"])

                if not await spawn_detached(handle(), name="consumer"):
                    continue
            self.alive()
            self.queue.remove(entry)

    def _turn(self, *, on: bool, payload: dict[str, Any]) -> None:
        if self.app is None or (not on and _superseded_by_a_newer_toggle(payload, self.app)):
            return
        if on:
            self.parked = self.parked and not self.app["isActive"]
        else:
            self.app["isActive"], self.parked = False, True

    async def tick(self) -> str:
        """One tick of the storage-release loop, and the deletes it started, to their end."""
        async def not_other_leader() -> bool:
            return True

        reconciler = storage_release.StorageReleaseReconciler(
            logger=logger, graph_provider=self.graph, config_service=self.settings,
            lock=SimpleNamespace(try_acquire=not_other_leader, refresh=not_other_leader), now_ms=lambda: self.now,
            start_connector_delete=storage_release._connector_delete_starter(logger, self.container, self.graph),
            lease_held=lambda connector_id: lease_is_held(self.settings, connector_id),
            notices=delete_notices.DeleteNotices(self.container.kafka_service(), logger),
        )
        outcome = await spawn_detached(reconciler.tick(search=True), name="tick")
        await runs_end()
        self.alive()
        return outcome

    async def live(self, *, minutes: int = 3 * 24 * 60) -> None:
        """Let the service work while time passes, 5 minutes a tick, until nothing is left to do or ``minutes`` are over."""
        idle = 0
        for _ in range(0, minutes, 5):
            await self.consume()
            await runs_end()
            self.alive()
            outcome = await self.tick()
            deleting = self.app is not None and self.app["status"] == "DELETING"
            idle = idle + 1 if outcome == "idle" and not (self.queue or self.owed() or deleting) else 0
            if idle == 2:
                return
            self.now += 5 * MINUTE_MS

    # -- what is left ----------------------------------------------------------------------------------------------------

    def owed(self) -> list[str]:
        return [
            k for k in self.settings.stored()
            if k.startswith(storage_release.PENDING_DIRECTORY) and self.values[k][0].get("connectorId")
        ]

    def note(self) -> dict[str, Any]:
        [key] = self.owed()
        return self.values[key][0]

    def sent(self) -> list[str]:
        return [event["eventType"] for event in self.cleanup_events]

    def untouched(self) -> bool:
        return (
            self.app is not None and self.app["status"] != "DELETING" and len(self.records) == 3 and bool(self.groups)
            and self.stored_files and CREDENTIALS in self.settings.stored()
        )

    def gone(self) -> bool:
        return (
            self.app is None and not self.records and not self.groups and not self.stored_files
            and CREDENTIALS not in self.settings.stored() and self.sent()[-1:] == ["deleteConnectorEntities"]
        )


class Graph:
    """What a delete asks of ``IGraphDBProvider``, for one org's one connector."""

    def __init__(self, world: World) -> None:
        self.w = world
        self.reads, self.lost_read = 0, None  # ``lost_read``: the number of the one read that gets no answer

    def _read(self) -> None:
        self.w.alive()
        self.reads += 1
        if self.w.graph_down or self.reads == self.lost_read:
            raise ConnectionError("graph down")

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False, **_: Any) -> dict[str, Any] | None:  # noqa: ANN401
        try:
            self._read()
        except ConnectionError:
            if raise_on_error:
                raise
            return None
        return copy.deepcopy(self.w.app) if collection == APPS and key == CONNECTOR else None

    async def get_edges_to_node(self, node_id: str, collection: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self._read()
        assert (node_id, collection) == (f"{APPS}/{CONNECTOR}", CollectionNames.ORG_APP_RELATION.value)
        return [{"from_id": org} for org in self.w.links]

    async def get_all_orgs(self, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self._read()
        return [{"_key": ORG}]

    async def get_org_apps(self, org_id: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self._read()
        return [copy.deepcopy(self.w.app)] if self.w.app and org_id == ORG else []

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list[Any], **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self._read()
        assert collection == APPS
        return [copy.deepcopy(self.w.app)] if self.w.app and self.w.app.get(field) in values else []

    async def get_nodes_by_filters(self, collection: str, filters: dict[str, Any], **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self._read()
        return [{"_key": g} for g in sorted(self.w.groups)] if collection == CollectionNames.RECORD_GROUPS.value else []

    async def get_records_by_status(self, _org: str, _connector: str, _statuses: object, *, after_key: str | None = None, **_: Any) -> list[Any]:  # noqa: ANN401
        self._read()
        return [SimpleNamespace(id=r) for r in sorted(self.w.records) if after_key is None or r > after_key]

    async def get_documents_paginated(self, collection: str, *, after_key: str = "", **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self._read()
        return [{"_key": g} for g in sorted(self.w.groups) if g > after_key] if collection == CollectionNames.RECORD_GROUPS.value else []

    async def get_existing_keys(self, collection: str, keys: list[str], **_: Any) -> set[str]:  # noqa: ANN401
        self._read()
        held = {CollectionNames.RECORD_GROUPS.value: self.w.groups, CollectionNames.APPS.value: {CONNECTOR} if self.w.app else set()}
        return set(held.get(collection, self.w.records)) & set(keys)

    async def update_node(self, key: str, collection: str, updates: dict[str, Any], **_: Any) -> bool:  # noqa: ANN401
        self._read()
        return await self.w.step("graph: update", lambda: self._write(updates))

    async def update_nodes_if(self, collection: str, updates_by_key: dict[str, dict[str, Any]], conditions: list[Any]) -> list[str]:
        self._read()
        updates = updates_by_key[CONNECTOR]

        def write() -> list[str]:
            if self.w.app is None or not all(holds(c, self.w.app) for c in conditions):
                return []
            self._write(updates)
            return [CONNECTOR]
        return await self.w.step(f"graph: status {updates.get('status')}", write)

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict[str, Any], expected: dict[str, Any], **_: Any) -> bool:  # noqa: ANN401
        self._read()

        def write() -> bool:
            if self.w.app is None or any(self.w.app.get(k) != v for k, v in expected.items()):
                return False
            return self._write(updates)
        return await self.w.step(f"graph: status {updates.get('status')}", write)

    def _write(self, updates: dict[str, Any]) -> bool:
        if self.w.app is None:
            return False
        self.w.app.update(updates)
        return True

    async def delete_connector_instance(self, connector_id: str, org_id: str, transaction: str | None = None) -> dict[str, Any]:
        self._read()
        w = self.w
        assert (connector_id, org_id) == (CONNECTOR, ORG)
        w.graph_deletes += 1
        if w.app is None:
            return {"success": False, "error": "not found"}
        assert not any("could not be removed" in title for title in w.told), "deleted after the person was told that it is back"
        if w.refusals:
            w.refusals -= 1
            return {"success": False, "error": "refused before anything was deleted"}
        await w.step("graph: records deleted", w.records.clear)
        if w.part_ways:
            w.part_ways -= 1
            return {"success": False, "partial": True, "error": "stopped part way"}
        await w.step("graph: groups deleted", w.groups.clear)
        await w.step("graph: connector deleted", lambda: setattr(w, "app", None))
        return {"success": True, **w.answer}


class Settings:
    """The configuration service: a dict with expiry, and the compare-and-set the delete's records rely on."""

    def __init__(self, world: World) -> None:
        self.w = world
        self.refuses_writes = self.away = False
        self.lose_answers = self.lose_writes = 0  # of the next writes: they are stored but not answered, or do not arrive

    def stored(self) -> list[str]:
        return [k for k, (_, until) in self.w.values.items() if until is None or until > self.w.now]

    def _get(self, key: str) -> Any:  # noqa: ANN401
        return copy.deepcopy(self.w.values[key][0]) if key in self.stored() else None

    async def _set(self, key: str, value: Any, ttl_seconds: int | None) -> bool:  # noqa: ANN401
        self.w.alive()
        if self.refuses_writes or self.away:
            raise ConnectionError("settings store refuses writes")
        if self.lose_writes:
            self.lose_writes -= 1
            raise ConnectionError("no answer")
        until = None if ttl_seconds is None else self.w.now + ttl_seconds * 1000
        await self.w.step(f"settings: {_short(key)}", lambda: self.w.values.__setitem__(key, (copy.deepcopy(value), until)))
        if self.lose_answers:
            self.lose_answers -= 1
            raise ConnectionError("no answer")
        return True

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        self.w.alive()
        if self.away:
            raise ConnectionError("settings store is away")
        value = self._get(key)
        return default if value is None else value

    async def set_config(self, key: str, value: Any, *, ttl_seconds: int | None = None, **_: Any) -> bool:  # noqa: ANN401
        return await self._set(key, value, ttl_seconds)

    async def create_config_if_absent(self, key: str, value: Any, *, ttl_seconds: int | None = None) -> bool:  # noqa: ANN401
        self.w.alive()
        return False if key in self.stored() else await self._set(key, value, ttl_seconds)

    async def update_config(self, key: str, mutate: Callable[[Any], Any], *, default: Any = None, **_: Any) -> bool:  # noqa: ANN401
        self.w.alive()
        value = self._get(key)
        updated = mutate(default if value is None else value)
        if updated is NO_CHANGE:
            return True
        return await self._set(key, updated, None)

    async def delete_config(self, key: str) -> bool:
        self.w.alive()
        if key not in self.stored():
            return False
        await self.w.step(f"settings: {_short(key)} removed", lambda: self.w.values.pop(key, None))
        return True

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        self.w.alive()
        return [k for k in self.stored() if k.startswith(directory)]


def _short(key: str) -> str:
    return key.removeprefix("/services/").split("/")[0] if "/pending/" in key else key.rsplit("/", 1)[-1]


class Broker:
    def __init__(self, world: World) -> None:
        self.w = world
        self.down = False

    async def send_message(self, topic: str, message: dict[str, Any], key: str | None = None) -> bool:
        self.w.alive()
        if self.down:
            raise ConnectionError("broker down")
        if topic in ("sync-events", "entity-events"):
            await self.w.step(f"event: {message['eventType']}", lambda: self.w.queue.append((topic, message, self.w.now)))
        elif topic == "record-events":
            await self.w.step(f"event: {message['eventType']}", lambda: self.w.cleanup_events.append(message))
        return True

    async def send_event(self, topic: str, event_type: str, payload: dict[str, Any], key: str | None = None) -> bool:
        return await self.send_message(topic, {"eventType": event_type, "payload": payload}, key)

    async def publish_notification(self, message: dict[str, Any]) -> bool:
        payload = message.get("payload")
        notice = payload["notification"] if isinstance(payload, dict) and "notification" in payload else message
        # As the notification service: one per key.
        seen = notice.get("dedupeKey")
        if seen is None or seen not in self.w.notices:
            await self.w.step("person told", lambda: (
                self.w.told.append(notice["title"]), self.w.told_to.append(notice["recipientUserIds"]), self.w.notices.add(seen),
            ))
        return True


class Files:
    """The stored files of the connector, released as ``StorageCleanupHelper`` does."""

    def __init__(self, world: World) -> None:
        self.w = world

    async def release_connector_storage(self, _org_id: str, _connector_id: str) -> Any:  # noqa: ANN401
        await self.w.step("files released", lambda: setattr(self.w, "stored_files", False))
        return SimpleNamespace(completed=True, reason=None, deleted=0)

    async def close(self) -> None:
        return None

    async def remove_pushed(self, *_: Any) -> bool:  # noqa: ANN401 - ``remove_mirror``
        if self.w.pushed_files_stay:
            self.w.pushed_files_stay -= 1
            return False
        await self.w.step("pushed files removed", lambda: setattr(self.w, "pushed_files", False))
        return True


class Container:
    """What the event service reads off the dependency-injection container."""

    def __init__(self, world: World) -> None:
        self.messaging_producer, self._settings = world.broker, world.settings
        self.connectors_map: dict[str, Any] = {}

    def config_service(self) -> Settings:
        return self._settings

    def org_config_factory(self, org_id: str | None = None) -> Settings:
        return self._settings

    def kafka_service(self) -> Broker:
        return self.messaging_producer

    def connector_notification_service(self) -> NotificationService:
        return NotificationService(self.messaging_producer, logger)

    def logger(self) -> logging.Logger:
        return logger


def install(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """Run the product's modules on ``world``: its clock, no waits between tries, and no vendor, Node or Redis call."""
    async def nothing(*_a: object, **_k: object) -> None:
        return None

    for module in (connector_delete_request, connector_intents, conversation_redaction_intents, delete_notices, event_service, storage_release):
        monkeypatch.setattr(module, "get_epoch_timestamp_in_ms", lambda: world.now)
    # A default argument keeps the function it was given when the module was loaded.
    monkeypatch.setitem(storage_release.release_connector_storage.__kwdefaults__, "now_ms", lambda: world.now)
    monkeypatch.setattr(event_service, "_DELETE_TRY_WAITS_S", (0.0, 0.0))
    monkeypatch.setattr(event_service, "_delete_turns", asyncio.Semaphore(event_service._DELETES_AT_ONCE))
    monkeypatch.setattr(event_service, "get_coordinator", lambda: None)
    monkeypatch.setattr(event_service.EventService, "_cancel_token_refresh", lambda *_a: None)
    for module in (event_service, storage_release):
        monkeypatch.setattr(module, "StorageCleanupHelper", lambda *_a: world.files)
    monkeypatch.setattr(storage_release, "_revoke_vendor_grants", nothing)
    monkeypatch.setattr(storage_release, "drop_version_time_demand", nothing, raising=False)  # Redis
    monkeypatch.setattr(event_service, "remove_mirror", world.files.remove_pushed)
    monkeypatch.setattr(paid_results_cleanup, "_replay_redis", nothing)
    monkeypatch.setattr(conversation_redaction_intents, "redact_record_text", nothing)
    return world
