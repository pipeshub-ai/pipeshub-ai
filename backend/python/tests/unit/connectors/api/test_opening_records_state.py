"""An original file is opened while its connector is not in memory.

The record gate is the only check of the reader: whoever may read the file gets it, with or without a right to change the
connector, whose state the load records in the connector's own name. Nobody else causes a load, and a connector that changed
while it loaded is not kept. Driven through the stream route.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, Response

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
)
from app.connectors.api import router as router_module
from app.connectors.core.base.connector import instance_lock
from app.connectors.services.event_service import evict_cached_connector
from app.edition_services import get_connector_registry_cls
from app.models.entities import RecordType
from app.services.graph_db.conditions import holds
from tests.support.record_access import InMemoryRecordAccess

if TYPE_CHECKING:
    from collections.abc import Iterator

ORG, CONNECTOR, RECORD, CREATOR = "org-1", "connector-1", "record-1", "creator-1"

KINDS = {
    "collection": {"type": Connectors.KNOWLEDGE_BASE.value, "scope": "personal"},
    "personal connector": {"type": "Drive", "scope": "personal"},
    "team connector": {"type": "Drive", "scope": "team"},
}


class _LoadLock(asyncio.Lock):
    """The load lock of the connector under test; ``contended`` is set once a caller has to wait for it."""

    def __init__(self) -> None:
        super().__init__()
        self.contended = asyncio.Event()

    async def acquire(self) -> bool:
        if self.locked():
            self.contended.set()
        return await super().acquire()


async def _another_waits() -> None:
    await instance_lock.connector_init_lock(CONNECTOR).contended.wait()


@pytest.fixture(autouse=True)
def _locks_of_this_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """The load locks are per connector id and live as long as the process; each test has an event loop of its own."""
    monkeypatch.setattr(instance_lock, "_init_locks", {CONNECTOR: _LoadLock()})
    monkeypatch.setattr(instance_lock, "_sign_in_changes", {})


def _document(kind: str) -> dict:
    return {"_key": CONNECTOR, "orgId": ORG, "createdBy": CREATOR, "isActive": True, "isAuthenticated": True,
            "name": "Files", **KINDS[kind]}


def _graph(kind: str, *readers: str, record_org: str = ORG, state: dict | None = None) -> MagicMock:
    record = MagicMock()
    record.id, record.org_id, record.connector_id = RECORD, record_org, CONNECTOR
    record.connector_name, record.record_type, record.origin = Connectors.KNOWLEDGE_BASE, RecordType.FILE, OriginTypes.UPLOAD
    record.external_record_id, record.record_name, record.is_placeholder = "doc-1", "a.txt", False

    async def get_document(key: object, collection: str, *_a: object, **_k: object) -> dict | None:
        if collection == CollectionNames.ORGS.value:
            return {"_key": key}
        if collection != CollectionNames.APPS.value or (state or {}).get("gone"):
            return None
        return {**_document(kind), **(state or {})}

    graph = AsyncMock()  # a store call not named here answers something truthy
    graph.get_record_by_id = AsyncMock(return_value=record)
    graph.get_document = AsyncMock(side_effect=get_document)
    access = InMemoryRecordAccess()
    for reader in readers:
        access = access.readable(reader, ORG, RECORD)
    access.serve(graph)
    return graph


def _connector() -> MagicMock:
    connector = MagicMock()
    connector.init = AsyncMock(return_value=True)
    connector.test_connection_and_access = AsyncMock(return_value=True)
    connector.last_action_items = None
    connector.cleanup = AsyncMock()
    connector.stream_record = AsyncMock(return_value=Response(content=b"text"))
    return connector


def _registry() -> MagicMock:
    registry = MagicMock()
    registry.update_connector_instance = AsyncMock(return_value={"_key": CONNECTOR})
    return registry


def _container(loaded: dict) -> SimpleNamespace:
    return SimpleNamespace(
        logger=lambda: MagicMock(), connectors_map=loaded, config_service=lambda: MagicMock(),
        connector_notification_service=lambda: MagicMock())


@contextlib.contextmanager
def _outside(create: AsyncMock) -> Iterator[None]:
    """What the route and the load reach outside this process; ``create`` is the connector factory."""
    with (
        patch.object(router_module, "refuse_hidden_demo_record", new=AsyncMock(return_value=None)),
        patch.object(router_module, "refuse_outside_connection", new=AsyncMock(return_value=None)),
        patch.object(router_module, "resolve_config_service", return_value=AsyncMock()),
        patch.object(router_module, "build_graph_data_store", return_value=MagicMock()),
        patch.object(router_module, "get_data_entities_processor_cls", return_value=MagicMock()),
        patch.object(router_module.ConnectorFactory, "create_connector", create),
        patch.object(router_module, "notify_connector_permissions_changed", AsyncMock()),
    ):
        yield


async def _ask(graph: MagicMock, user_id: str, registry: MagicMock, loaded: dict, *, role: str = "member") -> int:
    """The stream route's status for ``user_id``; ``loaded`` is the connectors in memory."""
    app = SimpleNamespace(container=_container(loaded), state=SimpleNamespace(connector_registry=registry))
    request = SimpleNamespace(
        state=SimpleNamespace(user={"userId": user_id, "orgId": ORG, "role": role}), app=app, headers={})
    try:
        response = await router_module.stream_record(request, RECORD, None, graph_provider=graph, config_service=MagicMock())
    except HTTPException as refusal:
        return refusal.status_code
    return response.status_code


@pytest.mark.parametrize(("user_id", "role"), [
    (CREATOR, "member"), ("admin-1", "admin"), ("reader-1", "member"),
], ids=["creator", "admin with the file shared", "permitted reader"])
@pytest.mark.parametrize("kind", list(KINDS))
async def test_whoever_may_read_the_file_opens_it_and_the_state_is_the_connectors_own(kind: str, user_id: str, role: str) -> None:
    graph, registry, loaded, connector = _graph(kind, user_id), _registry(), {}, _connector()

    with _outside(AsyncMock(return_value=connector)):
        status = await _ask(graph, user_id, registry, loaded, role=role)

    assert status == 200
    connector.stream_record.assert_awaited_once()
    assert loaded == {CONNECTOR: connector}
    registry.update_connector_instance.assert_awaited_once()
    written = registry.update_connector_instance.await_args.kwargs
    assert (written["user_id"], written["is_admin"]) == (CREATOR, True), "not judged by the reader's rights"


@pytest.mark.parametrize("kind", ["collection", "team connector"])
async def test_a_reader_who_may_not_change_the_connector_still_opens_the_file(kind: str) -> None:
    """With the registry itself, which lets only the creator of a personal one, or an admin or the creator of a team one, change it."""
    graph, connector = _graph(kind, "reader-1"), _connector()
    graph.update_node = AsyncMock(return_value=True)
    registry = get_connector_registry_cls()(MagicMock())
    registry._get_graph_provider = AsyncMock(return_value=graph)

    with _outside(AsyncMock(return_value=connector)):
        status = await _ask(graph, "reader-1", registry, {})

    assert status == 200


@pytest.mark.parametrize(("user_id", "role"), [("other-1", "member"), ("admin-1", "admin"), (CREATOR, "member")],
                         ids=["member", "admin", "creator"])
@pytest.mark.parametrize("kind", list(KINDS))
async def test_without_a_right_to_the_file_it_is_refused_and_nothing_is_loaded(kind: str, user_id: str, role: str) -> None:
    loaded: dict = {}
    create = AsyncMock(return_value=_connector())

    with _outside(create):
        status = await _ask(_graph(kind, "someone-else"), user_id, _registry(), loaded, role=role)

    assert status == 404
    create.assert_not_awaited()
    assert loaded == {}


async def test_a_file_of_another_organization_loads_nothing() -> None:
    create = AsyncMock(return_value=_connector())

    with _outside(create):
        status = await _ask(_graph("team connector", "reader-1", record_org="org-2"), "reader-1", _registry(), {})

    assert status == 404
    create.assert_not_awaited()


async def test_two_readers_at_once_load_it_once() -> None:
    graph, loaded, connector = _graph("team connector", "reader-1", "reader-2"), {}, _connector()

    async def slow_test() -> bool:
        await _another_waits()
        return True

    connector.test_connection_and_access = slow_test
    create = AsyncMock(return_value=connector)

    with _outside(create):
        answers = await asyncio.gather(*(_ask(graph, reader, _registry(), loaded) for reader in ("reader-1", "reader-2")))

    assert answers == [200, 200]
    create.assert_awaited_once()


@pytest.mark.parametrize("failing", ["init", "test_connection_and_access"])
async def test_a_connector_that_does_not_load_is_tried_once_and_says_so(failing: str) -> None:
    connector, loaded = _connector(), {}
    setattr(connector, failing, AsyncMock(return_value=False))
    create = AsyncMock(return_value=connector)

    with _outside(create):
        status = await _ask(_graph("team connector", "reader-1"), "reader-1", _registry(), loaded)

    assert status == 400
    create.assert_awaited_once()
    connector.cleanup.assert_awaited()
    assert loaded == {}


REVOKED = {"isAuthenticated": False, "credentialsRevokedAt": 9}


@pytest.mark.parametrize(("state", "status", "loads"), [
    (REVOKED, 200, True),
    ({**REVOKED, "isActive": False}, 409, False),
    ({"isActive": False}, 409, False),
    ({"status": "DELETING"}, 409, False),
], ids=["sign-in revoked, not yet switched off", "switched off by a revoked sign-in", "switched off", "being deleted"])
@pytest.mark.parametrize("kind", list(KINDS))
async def test_a_read_of_a_connector_that_is_not_healthy_loads_it_only_while_it_is_on(kind: str, state: dict, status: int, loads: bool) -> None:
    graph, registry, loaded = _graph(kind, "reader-1", state=state), _registry(), {}
    create = AsyncMock(return_value=_connector())

    with _outside(create):
        assert await _ask(graph, "reader-1", registry, loaded) == status

    assert create.await_count == int(loads)
    assert bool(loaded) == loads
    assert registry.update_connector_instance.await_count == int(loads)


@pytest.mark.parametrize("read_first", [False, True], ids=["not in memory", "loaded by a read"])
async def test_switching_on_after_a_revoked_sign_in_clears_its_mark_and_records_the_sign_in(read_first: bool) -> None:
    graph, registry, loaded = _graph("team connector", CREATOR, state=REVOKED), _registry(), {}
    create = AsyncMock(side_effect=lambda **_k: _connector())

    with _outside(create):
        if read_first:
            assert await _ask(graph, CREATOR, registry, loaded) == 200
        await router_module._ensure_connector_initialized(
            _container(loaded), CONNECTOR, "Drive", registry, graph, CREATOR, ORG,
            is_admin=True, logger=logging.getLogger("test"))

    updates = registry.update_connector_instance.await_args.kwargs["updates"]
    assert (updates["isAuthenticated"], updates["credentialsRevokedAt"]) == (True, None)
    registry.update_connector_instance.assert_awaited_once()


def _changing_while_it_loads(state: dict, change: dict, *, others: bool) -> MagicMock:
    """A connector during whose connection test the stored row changes."""
    connector = _connector()

    async def test_connection_and_access() -> bool:
        if others:
            await _another_waits()
        state.update(change)
        return True

    connector.test_connection_and_access = test_connection_and_access
    return connector


@pytest.mark.parametrize(("change", "status"), [
    ({"isActive": False}, 409), ({"status": "DELETING"}, 409), ({"gone": True}, 404), ({"orgId": "org-2"}, 404),
], ids=["switched off", "being deleted", "deleted", "another organization's"])
@pytest.mark.parametrize("readers", [1, 2], ids=["one reader", "two readers at once"])
@pytest.mark.parametrize("kind", list(KINDS))
async def test_what_happens_to_it_while_it_loads_is_seen_before_it_is_kept(kind: str, readers: int, change: dict,
                                                                           status: int) -> None:
    state, loaded = {"isActive": True}, {}
    names = ["reader-1", "reader-2"][:readers]
    graph = _graph(kind, *names, state=state)
    connector, registry = _changing_while_it_loads(state, change, others=readers > 1), _registry()

    with _outside(AsyncMock(return_value=connector)):
        answers = await asyncio.gather(*(_ask(graph, name, registry, loaded) for name in names))

    assert answers == [status] * readers
    assert loaded == {}
    registry.update_connector_instance.assert_not_awaited()
    connector.cleanup.assert_awaited()
    connector.stream_record.assert_not_awaited()


@pytest.mark.parametrize(("state", "status"), [({"status": "DELETING"}, 409), ({"orgId": "org-2"}, 404)],
                         ids=["being deleted", "another organization's"])
@pytest.mark.parametrize("kind", list(KINDS))
async def test_one_still_in_memory_serves_no_file(kind: str, state: dict, status: int) -> None:
    """A delete handled by another process leaves it in this one's memory. Switched off, one in memory is still served
    (``test_an_in_memory_disabled_connector_answers_as_it_always_did``)."""
    connector, create = _connector(), AsyncMock()
    loaded = {CONNECTOR: connector}

    with _outside(create):
        answer = await _ask(_graph(kind, "reader-1", state=state), "reader-1", _registry(), loaded)

    assert answer == status
    connector.stream_record.assert_not_awaited()
    create.assert_not_awaited()


@pytest.mark.parametrize(("user_id", "status"), [("reader-1", 200), ("other-1", 404)], ids=["reader", "no right"])
async def test_the_assistants_read_follows_the_same_rule(user_id: str, status: int) -> None:
    graph, registry, loaded = _graph("team connector", "reader-1"), _registry(), {}
    create = AsyncMock(return_value=_connector())
    app = SimpleNamespace(container=_container(loaded), state=SimpleNamespace(connector_registry=registry))
    request = SimpleNamespace(state=SimpleNamespace(user={"userId": user_id, "orgId": ORG}), app=app, headers={})

    with _outside(create):
        try:
            answer = (await router_module.get_record_content_internal(
                request, RECORD, None, graph_provider=graph, config_service=MagicMock(),
                claims={"orgId": ORG, "userId": user_id})).status_code
        except HTTPException as refusal:
            answer = refusal.status_code

    assert (answer, create.await_count, bool(loaded)) == (status, int(status == 200), status == 200)


async def _turn_on(graph: MagicMock, registry: MagicMock, loaded: dict) -> object:
    return await router_module._ensure_connector_initialized(
        _container(loaded), CONNECTOR, "Drive", registry, graph, CREATOR, ORG,
        is_admin=True, logger=logging.getLogger("test"))


def _slow_connector() -> MagicMock:
    connector = _connector()

    async def test_connection_and_access() -> bool:
        await _another_waits()
        return True

    connector.test_connection_and_access = test_connection_and_access
    return connector


async def test_a_read_that_waits_for_a_switch_on_uses_what_that_built() -> None:
    graph, registry, loaded, connector = _graph("team connector", "reader-1"), _registry(), {}, _slow_connector()
    create = AsyncMock(return_value=connector)

    with _outside(create):
        built, status = await asyncio.gather(_turn_on(graph, registry, loaded), _ask(graph, "reader-1", registry, loaded))

    assert (status, built is connector) == (200, True)
    create.assert_awaited_once()
    registry.update_connector_instance.assert_awaited_once()


async def test_a_switch_on_that_waits_for_a_read_uses_what_that_built() -> None:
    graph, registry, loaded = _graph("team connector", "reader-1"), _registry(), {}
    made: list[MagicMock] = []
    loading = asyncio.Event()

    def make(**_k: object) -> MagicMock:
        loading.set()
        made.append(_slow_connector())
        return made[-1]

    async def turn_on_later() -> object:
        await loading.wait()
        return await _turn_on(graph, registry, loaded)

    with _outside(AsyncMock(side_effect=make)):
        status, kept = await asyncio.gather(_ask(graph, "reader-1", registry, loaded), turn_on_later())

    assert (status, len(made)) == (200, 1)
    assert kept is made[-1]
    assert loaded[CONNECTOR] is made[-1]
    registry.update_connector_instance.assert_awaited_once()


async def _open_or_turn_on(reading: bool, graph: MagicMock, registry: MagicMock, loaded: dict) -> int:
    if reading:
        return await _ask(graph, "reader-1", registry, loaded)
    try:
        await _turn_on(graph, registry, loaded)
    except HTTPException as refusal:
        return refusal.status_code
    return 200


@pytest.mark.parametrize("recorded", [False, True], ids=["before its state is written", "while its state is written"])
@pytest.mark.parametrize("reading", [True, False], ids=["loaded for a file", "being turned on"])
async def test_a_sign_in_replaced_while_it_loads_is_not_undone_by_keeping_the_old_one(reading: bool, recorded: bool) -> None:
    """Saving new sign-in details drops the connector from memory, which finds nothing while one is still loading."""
    graph, registry, loaded, connector = _graph("team connector", "reader-1"), _registry(), {}, _connector()

    async def replaced(*_a: object, **_k: object) -> bool:
        instance_lock.note_sign_in_change(CONNECTOR)
        await evict_cached_connector(_container(loaded), CONNECTOR, logging.getLogger("test"))
        return True

    if recorded:
        registry.update_connector_instance = AsyncMock(side_effect=replaced)
    else:
        connector.test_connection_and_access = replaced

    with _outside(AsyncMock(return_value=connector)):
        assert await _open_or_turn_on(reading, graph, registry, loaded) == 409
        assert loaded == {}
        assert registry.update_connector_instance.await_count == int(recorded), "a replaced sign-in is not recorded as working"
        connector.cleanup.assert_awaited()
        connector.stream_record.assert_not_awaited()

        registry.update_connector_instance = AsyncMock(return_value={"_key": CONNECTOR})
        connector.test_connection_and_access = AsyncMock(return_value=True)
        assert await _open_or_turn_on(reading, graph, registry, loaded) == 200, "the next try loads it with the new sign-in"


@pytest.mark.parametrize("reading", [True, False], ids=["loaded for a file", "being turned on"])
async def test_the_late_event_of_an_earlier_switch_off_does_not_refuse_a_load(reading: bool) -> None:
    graph, registry, loaded, connector = _graph("team connector", "reader-1"), _registry(), {}, _connector()

    async def evicted() -> bool:
        await evict_cached_connector(_container(loaded), CONNECTOR, logging.getLogger("test"))
        return True

    connector.test_connection_and_access = evicted
    with _outside(AsyncMock(return_value=connector)):
        assert await _open_or_turn_on(reading, graph, registry, loaded) == 200
    assert loaded == {CONNECTOR: connector}


@pytest.mark.parametrize("before", [None, 9], ids=["was not revoked", "was revoked before"])
@pytest.mark.parametrize("reading", [True, False], ids=["loaded for a file", "being turned on"])
async def test_a_sign_in_revoked_just_before_the_write_stays_revoked(reading: bool, before: int | None) -> None:
    """The write names the mark the load read, so the store refuses it once another is there."""
    state = {"credentialsRevokedAt": before}
    graph, registry, loaded, connector = _graph("team connector", "reader-1", state=state), _registry(), {}, _connector()

    async def revoked_first(*, conditions: list, **_k: object) -> dict | None:
        state["credentialsRevokedAt"] = 12
        stored = {**_document("team connector"), **state}
        return stored if all(holds(c, stored) for c in conditions) else None

    registry.update_connector_instance = AsyncMock(side_effect=revoked_first)
    with _outside(AsyncMock(return_value=connector)):
        assert await _open_or_turn_on(reading, graph, registry, loaded) == 409
    assert loaded == {}
    connector.cleanup.assert_awaited()


@pytest.mark.parametrize("nth_read", [2, 3], ids=["before its state is written", "after"])
async def test_a_cancelled_open_closes_the_connector_it_loaded(nth_read: int) -> None:
    graph, registry, loaded, connector = _graph("team connector", "reader-1"), _registry(), {}, _connector()
    read, reading, seen = graph.get_document.side_effect, asyncio.Event(), 0

    async def get_document(key: object, collection: str, *a: object, **k: object) -> dict | None:
        nonlocal seen
        if collection == CollectionNames.APPS.value:
            seen += 1
            if seen == nth_read:
                reading.set()
                await asyncio.Event().wait()
        return await read(key, collection, *a, **k)

    async def load() -> object:
        return await router_module._ensure_connector_initialized(
            _container(loaded), CONNECTOR, "Drive", registry, graph, "reader-1", ORG,
            is_admin=False, logger=logging.getLogger("test"), for_file_read=True)

    graph.get_document = AsyncMock(side_effect=get_document)
    with _outside(AsyncMock(return_value=connector)):
        opening = asyncio.create_task(load())
        await reading.wait()
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening

    assert loaded == {}
    connector.cleanup.assert_awaited_once()


@pytest.mark.parametrize(("state", "status", "loaded_already"), [
    ({"isActive": False}, 409, False), ({"status": "DELETING"}, 409, False), ({"status": "DELETING"}, 409, True),
], ids=["switched off", "being deleted", "being deleted, still in memory"])
async def test_a_download_link_is_refused_where_the_stream_would_be(state: dict, status: int, loaded_already: bool) -> None:
    loaded = {CONNECTOR: _connector()} if loaded_already else {}
    app = SimpleNamespace(container=_container(loaded), state=SimpleNamespace(connector_registry=_registry()))
    request = SimpleNamespace(state=SimpleNamespace(user={"userId": "reader-1", "orgId": ORG}), app=app, headers={})
    graph = _graph("team connector", "reader-1", state=state)

    with _outside(AsyncMock()):
        try:
            answer = (await router_module.record_download_link(
                request, RECORD, version=None, graph_provider=graph, config_service=MagicMock())).status_code
        except HTTPException as refusal:
            answer = refusal.status_code

    assert answer == status
