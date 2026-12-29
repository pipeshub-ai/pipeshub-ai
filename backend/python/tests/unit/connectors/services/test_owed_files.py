"""Files of a delete stay on a saved list until they are gone, whatever happens to the messages.

The sender, the check in the storage-release loop and the indexing service's handler run here over one settings store and one
queue, on a clock the test moves.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.connectors.services import owed_files
from app.connectors.services.owed_files import (
    NOTICE_DIRECTORY,
    OWED_DIRECTORY,
    OwedFilesError,
    save_owed_files,
    save_then_send,
    send_owed_files,
)
from app.connectors.services.vector_cleanup_events import (
    STORED_DOCUMENTS_REASON_UPLOAD_ABANDONED,
    build_stored_document_cleanup_events,
)
from app.services.messaging.kafka.handlers import record as record_module
from app.utils.encryption.encryption_service import (
    EncryptionService,
    SecretUnavailable,
)
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import logged_line

ORG, KB = "org-1", "kb-1"
A, B = "65f1c0ffee0123456789abc1", "65f1c0ffee0123456789abc2"
MINUTE = 60 * 1000
HOUR = 60 * MINUTE
START = 1_800_000_000_000


class World:
    """``linked`` are the files a record names, ``stored`` those in storage; ``queue`` holds what the broker accepted."""

    def __init__(self) -> None:
        self.now = START
        self.config = InMemoryConfigService()
        self.stored, self.linked = {A, B}, {A, B}
        self.queue: list[dict[str, Any]] = []
        self.bell: list[dict[str, Any]] = []
        self.broker_up = self.storage_up = self.graph_up = True
        self.org: dict[str, Any] | None = {"isActive": True}
        self.kafka = MagicMock(publish_event=self._publish, publish_notification=self._notify)
        self.logger = MagicMock()

        graph = MagicMock(
            get_uploaded_document_ids=self._listed, get_linked_document_ids=self._linked, get_document=self._org,
        )
        processor = MagicMock(graph_provider=graph, sink_orchestrator=None)
        processor.processor.indexing_pipeline = MagicMock(purge_stored_documents=self._purge)
        producer = MagicMock(send_event=self._put_back)
        self.handler = record_module.RecordEventHandler(
            logger=MagicMock(), config_service=self.config, event_processor=processor, producer=producer,
        )

    async def _publish(self, _topic: str, event: dict[str, Any]) -> bool:
        if self.broker_up:
            self.queue.append(event["payload"])
        return self.broker_up

    async def _notify(self, message: dict[str, Any]) -> bool:
        if self.broker_up:
            self.bell.append(message)
        return self.broker_up

    async def _put_back(self, *, payload: dict[str, Any], **_: object) -> bool:
        self.queue.append(payload)
        return True

    async def _listed(self, _connector_id: str, *, among: list[str]) -> list[str]:
        return sorted(await self._linked(among))

    async def _linked(self, ids: list[str], **_: object) -> set[str]:
        if not self.graph_up:
            raise ConnectionError("graph down")
        return set(ids) & self.linked

    async def _org(self, *_: object, **__: object) -> dict[str, Any] | None:
        return self.org

    async def _purge(self, _org: str, ids: list[str]) -> list[str]:
        if not self.storage_up:
            return list(ids)
        self.stored -= set(ids)
        return []

    def events(self, *ids: str, **kwargs: object) -> list[dict[str, Any]]:
        return build_stored_document_cleanup_events(org_id=ORG, document_ids=ids or (A, B), connector_id=KB, **kwargs)

    async def ask(self, *ids: str, **kwargs: object) -> None:
        async def send(event: dict[str, Any]) -> None:
            if not await self._publish("record-events", event):
                raise ConnectionError("broker down")

        await save_then_send(self.config, self.events(*ids, **kwargs), send, self.logger)

    async def handle(self, payload: dict[str, Any]) -> None:
        async for _ in self.handler.process_event("deleteStoredDocuments", dict(payload)):
            pass

    async def drain(self, rounds: int = 20) -> None:
        """The queue until it is empty, or for as many messages as a day's retries would never need."""
        while self.queue and rounds:
            rounds -= 1
            await self.handle(self.queue.pop(0))

    async def check(self, leads: bool = True) -> None:
        lock = MagicMock(try_acquire=AsyncMock(return_value=leads))
        await send_owed_files(self.config, self.kafka, self.logger, lock, lambda: self.now)

    async def run_for(self, ms: int) -> None:
        end = self.now + ms
        while self.now < end:
            self.now += 5 * MINUTE
            await self.check()
            await self.drain()

    @property
    def entries(self) -> dict[str, Any]:
        return {k: v for k, v in self.config.values.items() if k.startswith(OWED_DIRECTORY)}

    @property
    def owed(self) -> list[str]:
        return sorted(d for e in self.entries.values() for d in e["payload"]["documentIds"])


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    for module in ("app.connectors.services.vector_cleanup_events", record_module.__name__):
        monkeypatch.setattr(f"{module}.get_epoch_timestamp_in_ms", lambda: w.now)
    return w


async def test_a_delete_that_works_leaves_no_entry_and_sends_no_second_message(world: World) -> None:
    await world.ask()
    assert world.owed == [A, B]
    world.linked = set()
    await world.drain()
    assert (world.stored, world.entries) == (set(), {})

    await world.run_for(2 * HOUR)
    assert world.queue == []


@pytest.mark.parametrize("outage_hours", [1, 30, 24 * 9])
async def test_a_message_lost_or_refused_for_its_age_is_replaced_by_a_new_one(world: World, outage_hours: int) -> None:
    await world.ask()
    world.linked = set()
    world.queue.clear()  # lost, or refused as stale once the consumer was back
    world.now += outage_hours * HOUR  # nothing ran

    await world.check()
    assert len(world.queue) == 1
    await world.drain()
    assert (world.stored, world.entries) == (set(), {})


async def test_with_the_broker_down_for_days_the_files_still_go(world: World) -> None:
    await world.ask()
    world.linked = set()
    world.queue.clear()
    world.broker_up = False
    await world.run_for(50 * HOUR)
    assert world.stored == {A, B}

    world.broker_up = True
    await world.run_for(7 * HOUR)
    assert (world.stored, world.entries) == (set(), {})


async def test_storage_down_for_days_keeps_the_entry_and_a_short_queue(world: World) -> None:
    await world.ask()
    world.linked = set()
    world.storage_up = False
    await world.run_for(50 * HOUR)
    assert world.owed == [A, B]
    assert world.queue == [], "each message ends by itself; the entry holds the files"

    world.storage_up = True
    await world.run_for(7 * HOUR)
    assert (world.stored, world.entries) == (set(), {})


async def test_an_unreadable_graph_removes_nothing_and_keeps_the_entry(world: World) -> None:
    await world.ask()
    world.graph_up, world.linked = False, set()
    await world.run_for(50 * HOUR)
    assert (world.stored, world.owed) == ({A, B}, [A, B])


async def test_a_delete_that_never_happened_keeps_its_files_and_nobody_is_told(world: World) -> None:
    """The service stopped between saving the entry and the graph delete, before or after the message went out."""
    await save_owed_files(world.config, world.events())
    await world.run_for(30 * HOUR)
    assert (world.stored, world.entries, world.bell) == ({A, B}, {}, [])


async def test_a_file_a_record_elsewhere_uses_is_kept(world: World) -> None:
    await world.ask()

    async def nothing_here(*_: object, **__: object) -> list[str]:
        return []

    world.handler.event_processor.graph_provider.get_uploaded_document_ids = nothing_here
    world.linked = {B}
    await world.drain()
    assert (world.stored, world.owed) == ({B}, [B])
    await world.run_for(30 * HOUR)
    assert (world.stored, world.entries) == ({B}, {})


async def test_an_abandoned_upload_that_a_record_names_is_settled_at_once(world: World) -> None:
    await world.ask(reason=STORED_DOCUMENTS_REASON_UPLOAD_ABANDONED)
    world.linked = {A}
    await world.drain()
    assert (world.stored, world.entries, world.queue) == ({A}, {}, [])


async def test_repeated_and_late_messages_take_out_only_what_they_settled(world: World) -> None:
    await world.ask()
    first = world.queue.pop()
    world.linked = {B}
    await world.handle(first)
    assert world.owed == [B]
    await world.handle({**first, "documentIds": [A]})  # an older, narrower copy
    assert world.owed == [B]
    world.linked = set()
    await world.handle(first)
    await world.handle(first)
    assert (world.stored, world.entries) == (set(), {})


async def test_a_message_whose_entry_is_gone_or_unreachable_retries_as_one_without(world: World) -> None:
    """A message of an earlier version has no entry either: the queue is then the only thing that holds the files."""
    world.linked, world.storage_up = set(), False
    for payload in (
        {"orgId": ORG, "documentIds": [A], "reschedules": 40},
        {"orgId": ORG, "documentIds": [A], "reschedules": 40, "owedId": "abc"},
    ):
        await world.handle(payload)
        assert world.queue.pop()["reschedules"] == 41

    await world.ask(A)
    world.config.update_config = AsyncMock(side_effect=ConnectionError("store down"))
    await world.handle({**world.queue.pop(), "reschedules": 40})
    assert world.queue.pop()["reschedules"] == 41
    assert world.owed == [A]


async def test_a_deleted_org_clears_its_entries(world: World) -> None:
    await world.ask()
    world.linked, world.storage_up, world.org = set(), False, {"isActive": False}
    await world.drain()
    assert world.entries == {}


async def test_an_entry_that_is_not_saved_stops_the_delete_before_a_message(world: World) -> None:
    world.config.create_config_if_absent = AsyncMock(return_value=False)
    with pytest.raises(OwedFilesError):
        await world.ask()
    assert world.queue == []


async def test_a_message_that_is_not_sent_stops_the_delete_and_takes_the_entry_back(world: World) -> None:
    world.broker_up = False
    with pytest.raises(ConnectionError):
        await world.ask()
    assert world.entries == {}


async def test_a_large_delete_is_saved_in_parts(world: World) -> None:
    ids = [f"{n:024x}" for n in range(12_000)]
    await save_owed_files(world.config, world.events(*ids))
    assert sorted(len(e["payload"]["documentIds"]) for e in world.entries.values()) == [2000, 5000, 5000]


async def test_two_copies_of_the_service_send_one_message(world: World) -> None:
    await save_owed_files(world.config, world.events())
    world.now += HOUR
    (key, seen), = world.entries.items()
    for _ in range(2):  # both read the entry before either claimed it
        assert await owed_files._send_again(world.config, world.kafka, world.logger, key, seen, world.now)
    assert len(world.queue) == 1

    world.now += 24 * HOUR
    await world.check(leads=False)
    assert len(world.queue) == 1


async def test_a_try_sends_the_files_that_are_left_by_then(world: World) -> None:
    await world.ask()
    (key, seen), = world.entries.items()
    world.linked = {B}
    await world.handle(world.queue.pop())
    world.queue.clear()
    await owed_files._send_again(world.config, world.kafka, world.logger, key, seen, world.now)
    assert [p["documentIds"] for p in world.queue] == [[B]]


async def test_the_waits_grow_to_six_hours_with_one_check_right_after_the_first_day(world: World) -> None:
    await save_owed_files(world.config, world.events())
    sent = []
    while world.now < START + 40 * HOUR:
        world.now += 5 * MINUTE
        await world.check()
        if world.queue:
            world.queue.clear()
            sent.append((world.now - START) // MINUTE)
    assert sent == [15, 45, 105, 225, 465, 825, 1185, 1445, 1805, 2165]


async def test_an_entry_the_broker_refuses_does_not_hold_up_the_next_one(world: World) -> None:
    await save_owed_files(world.config, world.events(A))
    world.now += MINUTE
    await save_owed_files(world.config, world.events(B))
    world.now += HOUR
    accept = world.kafka.publish_event

    async def refuse_a(topic: str, event: dict[str, Any]) -> bool:
        return False if A in event["payload"]["documentIds"] else await accept(topic, event)

    world.kafka.publish_event = refuse_a
    await world.check()
    await world.check()
    assert [p["documentIds"] for p in world.queue] == [[B]]


async def test_admins_are_told_once_when_files_wait_for_more_than_a_day_and_once_when_none_does(
    world: World, caplog: pytest.LogCaptureFixture,
) -> None:
    world.logger = logging.getLogger("test-owed-files")
    caplog.set_level(logging.WARNING, logger=world.logger.name)
    await world.ask()
    world.linked, world.storage_up = set(), False
    await world.run_for(24 * HOUR)
    assert world.bell == []
    await world.run_for(40 * HOUR)

    (told,) = world.bell
    assert told["message"] == (
        "2 deleted files could not be removed from storage yet. PipesHub keeps trying. Please check the storage settings."
    )
    assert (told["orgId"], told["recipientRoles"], told["recipientUserIds"]) == (ORG, ["admin"], [])
    line = logged_line(caplog.records, logging.WARNING, "owed_files.waiting")
    assert (line.org_id, line.files) == (ORG, 2)

    world.storage_up = True
    await world.run_for(14 * HOUR)
    assert [n["severity"] for n in world.bell] == ["warning", "success"]
    assert world.config.values == {}


async def test_a_notice_the_broker_did_not_take_is_sent_later_under_the_same_key(world: World) -> None:
    await save_owed_files(world.config, world.events())
    world.broker_up = False
    world.now += 26 * HOUR
    await world.check()
    since = world.config.values[f"{NOTICE_DIRECTORY}{ORG}"]["since"]
    world.broker_up = True
    world.now += HOUR
    await world.check()
    await world.check()
    assert [n["dedupeKey"] for n in world.bell] == [f"owed_files:{ORG}:{since}:waiting"]


async def test_an_entry_that_cannot_be_read_is_kept_and_not_reported_as_done(world: World) -> None:
    await save_owed_files(world.config, world.events())
    world.config.values[f"{NOTICE_DIRECTORY}{ORG}"] = {"since": 1, "told": True}
    read = world.config.get_config

    async def unreadable(key: str, *args: object, **kwargs: object) -> Any:  # noqa: ANN401
        if key.startswith(OWED_DIRECTORY):
            raise SecretUnavailable("undecryptable")
        return await read(key, *args, **kwargs)

    world.config.get_config = unreadable
    await world.check()
    assert (world.bell, len(world.entries)) == ([], 1)


async def test_a_store_that_does_not_answer_ends_the_check_quietly(world: World) -> None:
    world.config.list_keys_in_directory = AsyncMock(side_effect=ConnectionError("down"))
    world.logger = MagicMock(spec=logging.Logger)
    await world.check()
    assert world.bell == []


async def test_the_whole_path_on_the_real_settings_service(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    log = logging.getLogger("test-owed-files")
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("PIPESHUB_HARDENED", "false")
    store = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    store.logger, store.store = log, InMemoryKeyValueStore(log)
    store.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"k").hexdigest(), log)
    with patch.object(ConfigurationService, "_start_watch"):
        world.config = world.handler.config_service = ConfigurationService(log, store)

    await world.ask()
    world.linked, world.storage_up = {B}, False
    world.queue.clear()
    await world.run_for(2 * HOUR)
    assert len(await world.config.list_keys_in_directory(OWED_DIRECTORY)) == 1

    world.linked = set()
    await world.run_for(26 * HOUR)
    world.storage_up = True
    await world.run_for(7 * HOUR)
    assert world.stored == set()
    assert [n["severity"] for n in world.bell] == ["warning", "success"]
    for directory in (OWED_DIRECTORY, NOTICE_DIRECTORY):
        assert await world.config.list_keys_in_directory(directory) == []
