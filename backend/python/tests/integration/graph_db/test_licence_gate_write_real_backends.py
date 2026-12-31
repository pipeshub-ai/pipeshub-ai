"""The write side of the licence gate (design B), checked by what users can read, on a real Neo4j and ArangoDB.

Every check here asks ``check_access``, the one decision point of every read path, so a step that would let someone
in shows up as a read and not as a stored field. The sync runs through the production start path
(``EventService._start_sync_with_lease`` and ``run_sync_task``) with the real processor; only the connector is
scripted. The state table these tests cover is in the Option B plan, ``gate-write-state-tests.md``.

alice created the connector (``createdBy``) and is linked to it, as bob is; the limit leaves her what she already read. bob and, at the source, sometimes reads its content.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import (
    AppStatus,
    CollectionNames,
    Connectors,
    PermissionModel,
)
from app.connectors.core.base.connector.source_user_listing import Presence
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.permission_sync_gate import (
    PERMISSION_SYNC_LICENCE_KEY,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.connector_registry import ConnectorRegistry
from app.connectors.core.sync import licence_lift
from app.harness.knowledge.service import KnowledgePublications
from app.models.entities import AppUserGroup
from app.modules.graph_view.knowledge_reads import memberships
from app.services.graph_db.common.utils import (
    NOBODYS_ORG,
    held_by_another_org,
    org_id_from_app_edge,
)
from app.services.messaging.kafka.handlers.entity import EntityEventService
from app.services.permissions.structure_generation import structure_generation_of
from app.services.principal_lifecycle import org_purge
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.test_full_sync_unlink_real_backends import (
    _app_doc,
    _channel_shared_with_department,
    _cleanup,
    _department,
    _Sync,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from app.models.entities import MessageRecord
    from app.models.permission import Permission

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("licence-gate-write-it")

RECORDS = CollectionNames.RECORDS.value
RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
DAY_MS = 86_400_000
NAMES = ("m1", "m2", "m3")


class _ListedSync(_Sync):
    """Its messages name every channel they are in, as a Slack file does: the sync read all of who reads them, so
    nothing it kept holds the limit (``access_kept_unread``)."""

    def message(self, name: str, **kwargs: object) -> tuple[MessageRecord, list[Permission]]:
        record, grants = super().message(name, **kwargs)
        record.shared_groups_complete = True
        return record, grants


async def _seed(graph: object, org_id: str) -> _Sync:
    """As the full-sync suite seeds its world, under ``org_id`` (PostgreSQL holds an org id to 24 hex digits)."""
    run = uuid.uuid4().hex[:10]
    now = get_epoch_timestamp_in_ms()
    connector_id = f"slack-{run}"
    stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
    assert await graph.batch_upsert_nodes(
        [{"id": connector_id, "orgId": org_id, "name": "Slack", "type": Connectors.SLACK_WORKSPACE.value,
          "appGroup": "Slack", "scope": "team", "isActive": True, "createdBy": f"alice-{run}", **stamps}],
        collection=CollectionNames.APPS.value,
    )
    alice, bob = f"alice-{run}", f"bob-{run}"
    assert await graph.batch_upsert_nodes(
        [{"id": key, "userId": key, "orgId": org_id, "email": f"{key}@example.com", "isActive": True, **stamps}
         for key in (alice, bob)],
        collection=CollectionNames.USERS.value,
    )
    # The connector gate: both are linked, so only the limit keeps bob out.
    assert await graph.batch_create_edges(
        [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": connector_id,
          "to_collection": CollectionNames.APPS.value, "syncState": "NOT_STARTED", "lastSyncUpdate": now, **stamps}
         for key in (alice, bob)],
        collection=CollectionNames.USER_APP_RELATION.value,
    )
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.org_id = org_id
    producer = MagicMock()
    producer.send_messages = AsyncMock(side_effect=lambda topic, messages: [True] * len(messages))
    processor.messaging_producer = producer
    return _ListedSync(graph, processor, org_id, connector_id, alice, bob, now)


@contextlib.asynccontextmanager
async def _postgres(pool_max: int | None = None) -> AsyncIterator[tuple[object, str]]:
    """The PostgreSQL graph backend on a migrated database (PG_CORE_URL), with this test's org bound, as the
    service binds it; each run writes under its own org and removes it afterwards."""
    if not os.environ.get("PG_CORE_URL"):
        pytest.skip("PG_CORE_URL is not set")
    from app.core.db import DbConfig, KernelDB
    from app.core.org_context import OrgContext, bind
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    config = DbConfig.from_env("connectors")
    db = KernelDB(config if pool_max is None else dataclasses.replace(config, pool_max=pool_max, pool_min=1))
    await db.start()
    org = uuid.uuid4().hex[:24]
    try:
        with bind(OrgContext(org, None, "job", "job:test", "t")):
            try:
                yield PostgresGraphProvider(logger, db), org
            finally:
                await db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
                await db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
    finally:
        await db.close()


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def sync(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Sync]:
    if request.param == "postgres":
        async with _postgres() as (graph, org):
            seeded = await _seed(graph, org)
            try:
                yield seeded
            finally:
                await _cleanup(seeded)
        return
    try:
        graph = await (
            connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
            else connect_arango(logger, "kh_perm_write")
        )
    except Exception as exc:
        backend_unavailable(request.param, exc)
    seeded = await _seed(graph, f"org-{uuid.uuid4().hex[:10]}")
    try:
        yield seeded
    finally:
        await _cleanup(seeded)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            await disconnect()


# --- helpers ------------------------------------------------------------------------------------------------------

class _LicenceConfig(InMemoryConfigService):
    """The config store with the licence the Node backend publishes; every other key (a connector's source-account state)
    is kept as the store keeps it."""

    def __init__(self, licence: object, values: dict | None = None) -> None:
        super().__init__()
        self.licence = licence
        self.values = values if values is not None else {}

    async def get_config(self, key: str, *args: object, **kwargs: object) -> object:
        if key == PERMISSION_SYNC_LICENCE_KEY:
            if isinstance(self.licence, BaseException):
                raise self.licence
            return self.licence
        return await super().get_config(key, *args, **kwargs)


def _licence(proc: DataSourceEntitiesProcessor, value: object) -> None:
    """The licence the Node backend publishes, on a store that keeps its other values."""
    proc._reads_licence = True
    proc.config_service = _LicenceConfig(value, getattr(proc.config_service, "values", None))


LICENSED = {"allowed": True}
UNLICENSED = {"allowed": False}


def _restart(sync: _Sync, licence: object) -> None:
    """A new process: a fresh processor on the same store."""
    proc = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, sync.graph), _LicenceConfig(None, sync.processor.config_service.values))
    proc.org_id = sync.org_id
    proc.messaging_producer = sync.processor.messaging_producer
    sync.processor = proc
    _licence(proc, licence)


async def _readable(sync: _Sync, user: str, names: tuple[str, ...] = NAMES) -> set[str]:
    return {n for n in names if await sync.can_read(user, n)}


async def _run(sync: _Sync, script) -> None:
    """Run a full sync to its end; a run that fails (as some here must) is not an error of the test."""
    task, _lease = await sync.full_sync(script)
    done, _ = await asyncio.wait({task}, timeout=120)
    assert done, "the sync did not end"


async def _until(read, want: object, timeout: float = 30) -> None:
    """Wait for ``await read()`` to answer ``want``: for what the detached finalizer writes after the run's task."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while (got := await read()) != want:
        assert loop.time() < end, f"still {got!r}"
        await asyncio.sleep(0.2)


async def _limit(sync: _Sync) -> object:
    return (await _app_doc(sync)).get("accessLimit")


def _source(readers_of: dict[str, tuple[str, ...]], *, inherit: bool = False):  # noqa: ANN202
    """A source holding the channel (read by nobody directly) and these messages with these readers."""
    async def script(s: _Sync) -> None:
        await s.processor.on_new_record_groups([s.channel(readers=())])
        await s.processor.on_new_records([s.message(n, readers=r, inherit=inherit) for n, r in readers_of.items()])
    return script


async def _synced_before_the_upgrade(sync: _Sync) -> None:
    """The state a licensed install left: three messages, alice and bob reading each, and no limit."""
    await sync.processor.on_new_record_groups([sync.channel(readers=())])
    await sync.processor.on_new_records(
        [sync.message(n, readers=(sync.alice, sync.bob), inherit=False) for n in NAMES]
    )
    assert await _readable(sync, sync.bob) == set(NAMES)
    assert await _limit(sync) is None


# --- 1. a connector synced before the upgrade --------------------------------------------------------------------

async def test_a_connector_synced_before_the_upgrade_is_limited_before_its_first_unlicensed_write(sync: _Sync) -> None:
    """Ordering: the limit is stored before the script writes anything, so no instant of the run reads wider than it.
    Checked before the first write, after each batch, and after the finalizer; the edges stored before the upgrade
    are still there and admit nobody but the creator."""
    await _synced_before_the_upgrade(sync)
    seen: list[tuple[str, object, set[str], set[str]]] = []

    async def script(s: _Sync) -> None:
        seen.append(("before any write", await _limit(s), await _readable(s, s.bob), await _readable(s, s.alice)))
        await s.processor.on_new_record_groups([s.channel(readers=(s.alice, s.bob))])
        await s.processor.on_new_records([s.message("m4", readers=(s.alice, s.bob), inherit=False)])
        seen.append(("after a new record", await _limit(s), await _readable(s, s.bob, (*NAMES, "m4")),
                     await _readable(s, s.alice, (*NAMES, "m4"))))
        await s.processor.on_new_records([s.message(n, readers=(s.alice, s.bob), inherit=False) for n in NAMES])
        seen.append(("after an update", await _limit(s), await _readable(s, s.bob, (*NAMES, "m4")),
                     await _readable(s, s.alice, (*NAMES, "m4"))))

    _licence(sync.processor, UNLICENSED)
    await _run(sync, script)

    # m4 came while the connector may copy no access, so nothing gives it to anyone, its creator included.
    assert seen == [
        ("before any write", "CREATOR", set(), set(NAMES)),
        ("after a new record", "CREATOR", set(), set(NAMES)),
        ("after an update", "CREATOR", set(), set(NAMES)),
    ]
    assert await _readable(sync, sync.bob, (*NAMES, "m4")) == set()
    assert await _readable(sync, sync.alice, (*NAMES, "m4")) == set(NAMES)
    assert (await sync.links(RECORDS, await sync.record_id("m1")))["grants"] == 2, "bob's stored grant is kept"
    assert (await sync.links(RECORDS, await sync.record_id("m4")))["grants"] == 0, "no grant was copied"


async def test_the_limit_gives_the_creator_nothing_they_could_not_read_before(
    sync: _Sync, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m2 is bob's alone. Limited, alice reads what she read before and not m2. A connector limited while the limit still
    made it app-level is put right the same way (``set_model_under_limit``, from the startup sweep)."""
    from app.services.permissions.mode import graph_serves_scope_fields

    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)
    await _source({"m1": (sync.alice, sync.bob), "m2": (sync.bob,), "m3": (sync.alice,)})(sync)
    before = await _readable(sync, sync.alice)
    assert before == {"m1", "m3"}
    _licence(sync.processor, UNLICENSED)
    assert await sync.processor.apply_licence_gate(sync.connector_id, full_sync=False) is False
    assert await _limit(sync) == "CREATOR"
    assert await _readable(sync, sync.alice) == before
    assert await _readable(sync, sync.bob) == set()

    await sync.graph.update_node(sync.connector_id, CollectionNames.APPS.value, {"permissionModel": "APP_LEVEL"})
    generation = structure_generation_of(await _app_doc(sync))
    marked = AsyncMock(wraps=sync.graph.kh_scope_mark_changed)
    drops = AsyncMock()
    with patch.object(sync.graph, "kh_scope_mark_changed", marked), patch(
        "app.connectors.core.base.data_processor.data_source_entities_processor.notify_connector_permissions_changed",
        drops,
    ):
        assert await sync.processor.set_model_under_limit(sync.connector_id, "CREATOR", PermissionModel.RECORD_LEVEL) is True
    assert (await _app_doc(sync)).get("permissionModel") == "RECORD_LEVEL"
    if graph_serves_scope_fields(sync.graph):
        assert structure_generation_of(await _app_doc(sync)) == (generation or 0) + 1, "stamps computed before it are stale"
    else:
        assert structure_generation_of(await _app_doc(sync)) == generation, "no stamp graph (PostgreSQL): no generation"
    marked.assert_awaited_once_with(sync.connector_id)
    assert drops.await_count == 1
    assert await _readable(sync, sync.alice) == before
    assert await sync.processor.set_model_under_limit(sync.connector_id, "ORG", PermissionModel.APP_LEVEL) is False, "another limit"
    assert (await _app_doc(sync)).get("permissionModel") == "RECORD_LEVEL"


# --- 2. a lift that fails, and a restart ------------------------------------------------------------------------

async def test_a_failed_lift_and_a_restart_keep_the_connector_limited_until_a_licensed_full_sync_lifts_it(
    sync: _Sync,
) -> None:
    await _synced_before_the_upgrade(sync)
    _licence(sync.processor, UNLICENSED)
    await _run(sync, _source(dict.fromkeys(NAMES, (sync.alice,))))
    assert await _limit(sync) == "CREATOR"

    # Licensed: the source lets bob read m1 only. The lift's write fails.
    source = _source({"m1": (sync.alice, sync.bob), "m2": (sync.alice,), "m3": (sync.alice,)})
    _licence(sync.processor, LICENSED)
    with patch.object(DataSourceEntitiesProcessor, "clear_access_limit", AsyncMock(side_effect=ConnectionError("x"))):
        await _run(sync, source)
    assert await _limit(sync) == "CREATOR", "a failed lift keeps the limit"
    assert await _readable(sync, sync.bob) == set(), "and keeps it closed, though bob's grant on m1 is written"

    # A restart, licensed: the start of an incremental sync owes a full sync and lifts nothing.
    _restart(sync, LICENSED)
    assert await sync.processor.apply_licence_gate(sync.connector_id, full_sync=False) is False
    app = await _app_doc(sync)
    assert app.get("accessLimit") == "CREATOR" and app.get(ConnectorStateKeys.PENDING_FULL_SYNC) is True
    assert await _readable(sync, sync.bob) == set()

    await _run(sync, source)
    assert await _limit(sync) is None
    assert await _readable(sync, sync.bob) == {"m1"}, "after the lift, exactly what the source lets bob read"
    assert await _readable(sync, sync.alice) == set(NAMES)


# --- 3. nothing skipped while unlicensed becomes live after the lift ---------------------------------------------

async def test_no_grant_or_membership_kept_while_unlicensed_is_live_after_the_lift(sync: _Sync) -> None:
    """Licensed: bob reads m1 through a department shared the channel, and m2 by his own grant. Unlicensed, the
    source drops bob everywhere; every one of those writes is skipped and the department is kept as seen
    (``keep_skipped_groups``). Licensed again, the source has no department at all: after the lift bob reads
    nothing, so neither a stale grant, a stale membership nor the kept group was carried into the licensed run.
    While limited, the knowledge graph names the department to alice, the creator, and not to bob."""
    async def groups_shown(user: str) -> set[str]:
        return set((await memberships(sync.graph, user, sync.org_id, set())).values())

    department, members = await _department(sync)
    await sync.processor.on_new_record_groups([_channel_shared_with_department(sync)])
    await sync.processor.on_new_records([
        sync.message("m1", readers=(), inherit=True),
        sync.message("m2", readers=(sync.alice, sync.bob), inherit=False),
    ])
    assert await _readable(sync, sync.bob, ("m1", "m2")) == {"m1", "m2"}
    shown = await groups_shown(sync.bob)
    assert len(shown) == 1 and await groups_shown(sync.alice) == shown

    async def unlicensed_source(s: _Sync) -> None:
        await s.processor.batch_upsert_user_groups([department()])
        await s.processor.create_user_group_membership(f"src-{s.alice}", "dept-1", s.connector_id)
        await s.processor.on_new_record_groups([_channel_shared_with_department(s)])
        await s.processor.on_new_records([
            s.message("m1", readers=(), inherit=True),
            s.message("m2", readers=(s.alice,), inherit=False),
            s.message("m3", readers=(s.alice, s.bob), inherit=False),
        ])

    _licence(sync.processor, UNLICENSED)
    await _run(sync, unlicensed_source)
    assert await members() == {sync.alice, sync.bob}, "kept as stored while unlicensed"
    assert await _readable(sync, sync.bob) == set()
    assert await groups_shown(sync.bob) == set() and await groups_shown(sync.alice) == shown

    _licence(sync.processor, LICENSED)
    await _run(sync, _source({"m1": (sync.alice,), "m2": (sync.alice,), "m3": (sync.alice,)}))

    assert await _limit(sync) is None
    assert await _readable(sync, sync.bob) == set(), "no grant from before or during the limit let bob in"
    assert await _readable(sync, sync.alice) == set(NAMES)
    assert not await members() - {sync.alice}, "bob is in no group of the connector any more"


# --- 4. the licence changing in the middle of a run ---------------------------------------------------------------

async def test_a_licence_that_lapses_mid_sync_leaves_nobody_reading_what_the_source_took_away(sync: _Sync) -> None:
    """The run starts licensed with no limit. Partway the licence lapses (the cached answer ages out), and the source
    then takes bob off m1. That write is skipped, so either the connector is limited or bob's grant must go:
    otherwise bob keeps reading what the source no longer lets him read, on a connector nobody limited."""
    await _synced_before_the_upgrade(sync)

    async def script(s: _Sync) -> None:
        await s.processor.on_new_record_groups([s.channel(readers=())])
        _licence(s.processor, UNLICENSED)
        await s.processor.on_new_records([s.message(n, readers=(s.alice,), inherit=False) for n in NAMES])

    _licence(sync.processor, LICENSED)
    await _run(sync, script)

    assert await _readable(sync, sync.bob) == set(), f"limit={await _limit(sync)!r}"
    assert await _readable(sync, sync.alice) == set(NAMES)


async def test_a_run_that_fails_after_its_licence_lapsed_still_leaves_the_connector_limited(sync: _Sync) -> None:
    await _synced_before_the_upgrade(sync)

    async def script(s: _Sync) -> None:
        _licence(s.processor, UNLICENSED)
        await s.processor.on_new_records([s.message("m1", readers=(s.alice,), inherit=False)])
        raise ConnectionError("the source went away partway")

    _licence(sync.processor, LICENSED)
    await _run(sync, script)
    assert await _limit(sync) == "CREATOR"
    assert await _readable(sync, sync.bob) == set()


async def test_a_run_killed_right_after_its_first_skipped_write_leaves_the_connector_limited(sync: _Sync) -> None:
    """No end of run at all (a crash or a kill), so the end-of-run backstop never runs: the first skipped write
    itself must have set the limit. Restarted licensed, the connector stays limited until a licensed full sync."""
    await _synced_before_the_upgrade(sync)
    _licence(sync.processor, LICENSED)
    assert await sync.processor.apply_licence_gate(sync.connector_id, full_sync=True) is False, "no limit to lift"
    _licence(sync.processor, UNLICENSED)
    await sync.processor.on_new_records([sync.message("m1", readers=(sync.alice,), inherit=False)])
    # The process dies here: no finalizer, no end of run.

    _restart(sync, LICENSED)
    assert await _limit(sync) == "CREATOR"
    assert await _readable(sync, sync.bob) == set(), "nobody outside the limit reads anything"
    assert await _readable(sync, sync.alice) == set(NAMES)
    assert await sync.processor.apply_licence_gate(sync.connector_id, full_sync=False) is False
    assert await _limit(sync) == "CREATOR", "an incremental sync does not lift it"

    await _run(sync, _source({"m1": (sync.alice,), "m2": (sync.alice, sync.bob), "m3": (sync.alice,)}))
    assert await _limit(sync) is None
    assert await _readable(sync, sync.bob) == {"m2"}


async def test_a_limit_that_cannot_be_set_at_the_first_skipped_write_fails_the_run_before_more_content(
    sync: _Sync,
) -> None:
    await _synced_before_the_upgrade(sync)

    async def script(s: _Sync) -> None:
        await s.processor.on_new_record_groups([s.channel(readers=())])
        _licence(s.processor, UNLICENSED)
        await s.processor.on_new_records([s.message("m4", readers=(s.alice,), inherit=False)])

    real_set = DataSourceEntitiesProcessor.set_access_limit
    calls: list[str] = []

    async def first_write_refused(self: DataSourceEntitiesProcessor, connector_id: str, limit: object) -> None:
        calls.append(connector_id)
        if len(calls) == 1:
            raise ConnectionError("the limit write was refused")
        await real_set(self, connector_id, limit)

    _licence(sync.processor, LICENSED)
    with patch.object(DataSourceEntitiesProcessor, "set_access_limit", first_write_refused):
        await _run(sync, script)
        # The end of the run (its detached finalizer) sets the limit the first skip owed.
        await _until(lambda: _limit(sync), "CREATOR")
    assert await sync.graph.get_record_by_external_id(sync.connector_id, f"m4-{sync.connector_id}") is None, (
        "no record is written under access that could not be limited"
    )
    assert len(calls) == 2
    assert await _readable(sync, sync.bob) == set()


async def test_a_licence_returning_mid_sync_writes_access_again_but_does_not_lift(sync: _Sync) -> None:
    await _synced_before_the_upgrade(sync)

    async def script(s: _Sync) -> None:
        await s.processor.on_new_record_groups([s.channel(readers=())])
        _licence(s.processor, LICENSED)
        await s.processor.on_new_records([s.message(n, readers=(s.alice, s.bob), inherit=False) for n in NAMES])

    _licence(sync.processor, UNLICENSED)
    await _run(sync, script)
    assert await _limit(sync) == "CREATOR", "only a full sync that started licensed lifts"
    assert await _readable(sync, sync.bob) == set()

    await _run(sync, _source({"m1": (sync.alice,), "m2": (sync.alice, sync.bob), "m3": (sync.alice,)}))
    assert await _limit(sync) is None
    assert await _readable(sync, sync.bob) == {"m2"}


async def test_a_licence_read_that_fails_mid_sync_neither_lifts_nor_opens(sync: _Sync) -> None:
    await _synced_before_the_upgrade(sync)
    _licence(sync.processor, UNLICENSED)
    await _run(sync, _source(dict.fromkeys(NAMES, (sync.alice,))))

    async def script(s: _Sync) -> None:
        await s.processor.on_new_record_groups([s.channel(readers=())])
        await s.processor.on_new_records([s.message("m1", readers=(s.alice, s.bob), inherit=False)])
        _licence(s.processor, ConnectionError("config store down"))
        await s.processor.on_new_records([s.message("m2", readers=(s.alice, s.bob), inherit=False)])

    _licence(sync.processor, LICENSED)
    await _run(sync, script)
    assert await _limit(sync) == "CREATOR"
    assert await _readable(sync, sync.bob) == set(), "bob's grant on m1 was written, and the limit still holds"


async def test_a_licence_read_that_fails_at_start_writes_nothing_and_opens_nothing(sync: _Sync) -> None:
    await _synced_before_the_upgrade(sync)
    ran = asyncio.Event()

    async def script(s: _Sync) -> None:
        ran.set()

    _licence(sync.processor, ConnectionError("config store down"))
    await _run(sync, script)
    assert not ran.is_set(), "the source is not read"
    assert await _limit(sync) is None
    assert await _readable(sync, sync.bob) == set(NAMES), "unchanged"


# --- 5. a lapse after a lift, and coming back ---------------------------------------------------------------------

async def test_a_lapse_after_a_lift_limits_again_at_the_next_sync_start_and_a_returning_key_lifts_again(
    sync: _Sync,
) -> None:
    await _synced_before_the_upgrade(sync)
    _licence(sync.processor, UNLICENSED)
    await _run(sync, _source(dict.fromkeys(NAMES, (sync.alice, sync.bob))))
    _licence(sync.processor, LICENSED)
    await _run(sync, _source(dict.fromkeys(NAMES, (sync.alice, sync.bob))))
    assert await _limit(sync) is None and await _readable(sync, sync.bob) == set(NAMES)

    seen: list[set[str]] = []

    async def script(s: _Sync) -> None:
        seen.append(await _readable(s, s.bob))
        await _source(dict.fromkeys(NAMES, (s.alice, s.bob)))(s)

    _licence(sync.processor, UNLICENSED)
    await _run(sync, script)
    assert seen == [set()], "limited again before the source is read"
    assert await _limit(sync) == "CREATOR"
    assert await _readable(sync, sync.bob) == set()

    _licence(sync.processor, LICENSED)
    await _run(sync, _source({"m1": (sync.alice,), "m2": (sync.alice, sync.bob), "m3": (sync.alice,)}))
    assert await _limit(sync) is None and await _readable(sync, sync.bob) == {"m2"}


# --- 6. what is never limited -------------------------------------------------------------------------------------

@pytest.mark.parametrize(("type_", "scope"), [
    (Connectors.WEB.value, "team"),
    (Connectors.S3.value, "team"),
    (Connectors.POSTGRESQL.value, "team"),
    (Connectors.SLACK_WORKSPACE.value, "personal"),
])
async def test_open_types_and_personal_connectors_are_never_limited_and_copy_access_as_before(
    sync: _Sync, type_: str, scope: str,
) -> None:
    await sync.graph.update_node(sync.connector_id, CollectionNames.APPS.value, {"type": type_, "scope": scope})
    _licence(sync.processor, UNLICENSED)
    await _run(sync, _source({"m1": (sync.alice, sync.bob), "m2": (sync.alice,), "m3": (sync.alice,)}))
    assert await _limit(sync) is None
    assert await _readable(sync, sync.bob) == {"m1"}, "the source's access, copied"


async def test_a_type_missing_from_the_open_list_is_limited(sync: _Sync) -> None:
    """Fail closed: a type nobody listed (a connector added later) is gated."""
    await sync.graph.update_node(sync.connector_id, CollectionNames.APPS.value, {"type": "SOME_NEW_SOURCE"})
    await _synced_before_the_upgrade(sync)
    _licence(sync.processor, UNLICENSED)
    await _run(sync, _source(dict.fromkeys(NAMES, (sync.alice, sync.bob))))
    assert await _limit(sync) == "CREATOR"
    assert await _readable(sync, sync.bob) == set()


# --- 7. a stamp refresh that fails after the limit committed (design B, "trap for step 4") -----------------------

async def test_a_refresh_that_fails_after_the_limit_committed_leaves_it_closed_and_the_next_start_refreshes(
    sync: _Sync,
) -> None:
    await _synced_before_the_upgrade(sync)
    real_mark = sync.graph.kh_scope_mark_changed
    marks: list[str] = []

    async def failing_mark(connector_id: str) -> None:
        marks.append(connector_id)
        raise ConnectionError("stamp store down")

    ran = asyncio.Event()

    async def script(s: _Sync) -> None:
        ran.set()
        await _source(dict.fromkeys(NAMES, (s.alice, s.bob)))(s)

    _licence(sync.processor, UNLICENSED)
    with patch.object(sync.graph, "kh_scope_mark_changed", failing_mark):
        await _run(sync, script)
    assert marks == [sync.connector_id] and not ran.is_set(), "the run did not start"
    assert await _limit(sync) == "CREATOR", "the write had committed"
    assert await _readable(sync, sync.bob) == set(), "closed from the commit on"

    calls: list[str] = []

    async def counting_mark(connector_id: str) -> None:
        calls.append(connector_id)
        await real_mark(connector_id)

    with patch.object(sync.graph, "kh_scope_mark_changed", counting_mark):
        await _run(sync, script)
    assert calls == [sync.connector_id] and ran.is_set(), "the next start runs the refresh again, then the sync"
    assert await _readable(sync, sync.bob) == set()


# --- 8. the startup sweep -----------------------------------------------------------------------------------------

async def test_the_startup_sweep_limits_a_connector_that_never_syncs_again(sync: _Sync) -> None:
    await _synced_before_the_upgrade(sync)
    container = MagicMock()
    container.logger.return_value = logger
    container.config_service.return_value = MagicMock(get_config=AsyncMock(return_value=UNLICENSED))
    container.data_store = AsyncMock(return_value=GraphDataStore(logger, sync.graph))
    registry = ConnectorRegistry(container)

    with patch("app.connectors.core.base.data_processor.data_source_entities_processor."
               "notify_connector_permissions_changed", AsyncMock()):
        await registry._limit_unlicensed_connectors(sync.org_id, [await _app_doc(sync)])

    app = await _app_doc(sync)
    assert app.get("accessLimit") == "CREATOR" and app.get("permissionModel") != "APP_LEVEL"
    assert await _readable(sync, sync.bob) == set()
    assert await _readable(sync, sync.alice) == set(NAMES)


# --- 9. the watcher reads the limit off each backend --------------------------------------------------------------

async def _only_this_org(sync: _Sync):  # noqa: ANN202
    """The watcher walks every org; the graph stores are shared with other suites, so only this test's org is
    visited. It is given what ``get_org_apps`` reads: an org node and its edge to the app."""
    await sync.graph.batch_upsert_nodes([{"id": sync.org_id, "isActive": True, "accountType": "enterprise",
                                          "createdAtTimestamp": sync.now, "updatedAtTimestamp": sync.now}],
                                        collection=CollectionNames.ORGS.value)
    await sync.graph.batch_create_edges([{
        "from_id": sync.org_id, "from_collection": CollectionNames.ORGS.value, "to_id": sync.connector_id,
        "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": sync.now,
    }], collection=CollectionNames.ORG_APP_RELATION.value)

    async def visit(_graph, _job, work, _logger, **_kw) -> list[str]:
        await work(sync.org_id)
        return []
    return patch.object(licence_lift, "for_each_org", visit)


async def test_the_licence_watcher_queues_a_limited_idle_connector_and_drains_it_until_it_runs(sync: _Sync) -> None:
    await _synced_before_the_upgrade(sync)
    _licence(sync.processor, UNLICENSED)
    await _run(sync, _source(dict.fromkeys(NAMES, (sync.alice,))))
    assert await _limit(sync) == "CREATOR"
    await sync.graph.update_node(sync.connector_id, CollectionNames.APPS.value, {
        "status": AppStatus.IDLE.value, ConnectorStateKeys.IS_ACTIVE: True,
        ConnectorStateKeys.IS_AUTHENTICATED: True, ConnectorStateKeys.PENDING_FULL_SYNC: False,
    })
    drain = AsyncMock(return_value=[])
    try:
        with await _only_this_org(sync), patch.object(licence_lift, "drain_queued_syncs", drain):
            tries: dict[str, int] = {}
            done = await licence_lift.queue_limited_full_syncs(sync.graph, logger, tries)
            app = await _app_doc(sync)
            assert done is False, "watched until it is lifted"
            assert app.get("status") == AppStatus.QUEUED.value
            assert app.get(ConnectorStateKeys.PENDING_FULL_SYNC) is True
            assert app.get(ConnectorStateKeys.PENDING_RESYNC) is True
            assert drain.await_count == 1 and tries == {sync.connector_id: 1}

            # Still queued at the next check (the drain did not publish it): drained again, not queued again.
            before = app.get("queuedAtTimestamp")
            assert await licence_lift.queue_limited_full_syncs(sync.graph, logger, tries) is False
            assert drain.await_count == 2 and tries == {sync.connector_id: 1}
            assert (await _app_doc(sync)).get("queuedAtTimestamp") == before
            assert await _readable(sync, sync.bob) == set(), "queueing opens nothing"

            # The queued full sync runs licensed and lifts (ArangoDB stores null, the others remove the field).
            _licence(sync.processor, LICENSED)
            await sync.graph.update_node(sync.connector_id, CollectionNames.APPS.value, {"status": AppStatus.IDLE.value})
            await _run(sync, _source({"m1": (sync.alice, sync.bob), "m2": (sync.alice,), "m3": (sync.alice,)}))
            assert await _limit(sync) is None
            drain.reset_mock()
            assert await licence_lift.queue_limited_full_syncs(sync.graph, logger, tries) is True, "nothing to watch"
            drain.assert_not_awaited()
            assert await _readable(sync, sync.bob) == {"m1"}
    finally:
        await sync.graph.delete_nodes_and_edges([sync.org_id], CollectionNames.ORGS.value)


# --- 10. a webhook or an event outside a run -----------------------------------------------------------------------

async def test_a_grant_written_outside_a_run_on_a_limited_connector_admits_nobody(sync: _Sync) -> None:
    """Event and webhook writes that do not go through a run (``upsert_permission_edge``,
    ``add_user_to_group``-style calls) are skipped while unlicensed, and the limit holds either way."""
    await _synced_before_the_upgrade(sync)
    _licence(sync.processor, UNLICENSED)
    await _run(sync, _source(dict.fromkeys(NAMES, (sync.alice,))))
    from app.models.permission import EntityType, Permission, PermissionType

    old = await sync.processor.upsert_permission_edge(
        sync.bob, CollectionNames.USERS.value, await sync.record_id("m2"), RECORDS,
        Permission(email=f"{sync.bob}@example.com", entity_type=EntityType.USER, type=PermissionType.OWNER),
        connector_id=sync.connector_id,
    )
    assert old is None
    assert await _readable(sync, sync.bob) == set()
    group = AppUserGroup(id=f"g-{sync.connector_id}", app_name=Connectors.SLACK_WORKSPACE,
                         connector_id=sync.connector_id, source_user_group_id="g-1", name="G", org_id=sync.org_id)
    await sync.processor.batch_upsert_user_groups([group])
    assert await sync.graph.get_user_group_by_external_id(sync.connector_id, "g-1") is None, "skipped"


# --- 11. with search stamps on, the limit and its lift are seen ----------------------------------------------------

async def test_with_stamps_on_setting_and_lifting_the_limit_each_move_the_generation_and_refresh(
    sync: _Sync, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scope fields on (the default): each write of the limit bumps the connector's structure generation in its own
    transaction (stamps computed before it are stale), then marks the knowledge-hub stamps changed and drops the
    search cache's access lists. A graph store with no stamp graph (PostgreSQL) computes no stamp, so its writes keep
    no generation: the refreshes still run there."""
    from app.config.constants.arangodb import AccessLimit
    from app.services.permissions.mode import graph_serves_scope_fields

    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)
    await _synced_before_the_upgrade(sync)
    marks: list[str] = []
    real_mark = sync.graph.kh_scope_mark_changed

    async def mark(connector_id: str) -> None:
        marks.append(connector_id)
        await real_mark(connector_id)

    drops = AsyncMock()
    with patch.object(sync.graph, "kh_scope_mark_changed", mark), patch(
        "app.connectors.core.base.data_processor.data_source_entities_processor.notify_connector_permissions_changed",
        drops,
    ):
        before = structure_generation_of(await _app_doc(sync))
        await sync.processor.set_access_limit(sync.connector_id, AccessLimit.CREATOR)
        limited = structure_generation_of(await _app_doc(sync))
        assert await _readable(sync, sync.bob) == set()
        await sync.processor.clear_access_limit(sync.connector_id, PermissionModel.RECORD_LEVEL)
        lifted = structure_generation_of(await _app_doc(sync))

    if graph_serves_scope_fields(sync.graph):
        assert before is not None and limited == before + 1 and lifted == limited + 1, (before, limited, lifted)
    else:
        assert before == limited == lifted, (before, limited, lifted)
    assert marks == [sync.connector_id, sync.connector_id]
    assert drops.await_count == 2
    assert await _readable(sync, sync.bob) == set(NAMES), "lifted: the stored grants decide again"


# --- 12. PostgreSQL: the limit is not written inside the record transaction ------------------------------------

async def test_on_postgres_concurrent_slices_whose_licence_lapses_limit_without_waiting_on_the_pool() -> None:
    """Every sync in flight sees the lapse at once (the licence answer is process-wide). Four connectors write a slice
    each at the same moment on a pool of two connections: had each taken a second connection for the limit while
    holding its slice's, all would wait for the pool until the acquire timed out and none would be limited."""
    async with _postgres(pool_max=2) as (graph, org):
        syncs = [await _seed(graph, org) for _ in range(4)]
        config = MagicMock(get_config=AsyncMock(return_value=LICENSED))
        for s in syncs:
            await s.processor.on_new_record_groups([s.channel(readers=())])
            await s.processor.on_new_records([s.message("m1", readers=(s.alice, s.bob), inherit=False)])
            s.processor._reads_licence = True
            s.processor.config_service = config
            assert await s.processor.apply_licence_gate(s.connector_id, full_sync=False) is False
        lapsed = MagicMock(get_config=AsyncMock(return_value=UNLICENSED))
        for s in syncs:
            s.processor.config_service = lapsed

        await asyncio.wait_for(asyncio.gather(*(
            s.processor.on_new_records([s.message(n, readers=(s.alice,), inherit=False) for n in ("m1", "m2")])
            for s in syncs
        )), timeout=60)

        for s in syncs:
            assert await _limit(s) == "CREATOR"
            assert await _readable(s, s.bob, ("m1", "m2")) == set()
            assert await _readable(s, s.alice, ("m1", "m2")) == {"m1"}, "m2 is new: no access was copied for it"


# --- 13. inherit edges, source-account links and empty grants while limited ------------------------------------

def _groups(s: _Sync, *, channel_inherits: bool, thread_inherits: bool, readers: tuple[str, ...]):  # noqa: ANN202
    """The channel (top level, under the app) and a thread under it, with whether each inherits from above."""
    channel, grants = s.channel(readers=readers)
    channel.inherit_permissions = channel_inherits
    thread, _ = s.thread("t", created=s.now - DAY_MS)
    thread.inherit_permissions = thread_inherits
    return [(channel, grants), (thread, [s.grant(s.alice)])]


async def test_inherit_edges_kept_while_limited_admit_nobody_after_the_lift_once_the_source_breaks_them(
    sync: _Sync,
) -> None:
    """Group inherit edges are the source's access, so while unlicensed they stay as stored. Licensed, the channel
    inherits from the app (everyone linked to it) and the thread from the channel. Unlicensed, the source breaks both:
    the edges are kept and the limit hides what they reach. Licensed again, the full sync removes them: after the lift
    bob reads nothing."""
    def source(channel_inherits: bool, thread_inherits: bool):  # noqa: ANN202
        async def script(s: _Sync) -> None:
            await s.processor.on_new_record_groups(_groups(
                s, channel_inherits=channel_inherits, thread_inherits=thread_inherits, readers=(s.alice,),
            ))
            await s.processor.on_new_records([
                s.message("mc", readers=(), inherit=True),
                s.message("mt", thread="t", readers=(), inherit=True),
            ])
        return script

    await source(True, True)(sync)
    channel_id = (await sync.graph.get_record_group_by_external_id(sync.connector_id, f"C-{sync.connector_id}")).id
    thread_id = await sync.group_id("t")
    assert (await sync.links(RECORD_GROUPS, channel_id))["inherits"] == 1, "the channel's edge to the app"
    assert (await sync.links(RECORD_GROUPS, thread_id))["inherits"] == 1

    _licence(sync.processor, UNLICENSED)
    await _run(sync, source(False, False))
    assert (await sync.links(RECORD_GROUPS, channel_id))["inherits"] == 1, "kept as stored while unlicensed"
    assert (await sync.links(RECORD_GROUPS, thread_id))["inherits"] == 1
    assert await _readable(sync, sync.bob, ("mc", "mt")) == set(), "the limit holds"

    _licence(sync.processor, LICENSED)
    await _run(sync, source(False, False))
    assert await _limit(sync) is None
    assert (await sync.links(RECORD_GROUPS, channel_id))["inherits"] == 0
    assert (await sync.links(RECORD_GROUPS, thread_id))["inherits"] == 0
    assert await _readable(sync, sync.bob, ("mc", "mt")) == set(), "no inherit edge kept while limited admits bob"
    assert await _readable(sync, sync.alice, ("mc", "mt")) == {"mc", "mt"}


async def test_a_source_account_link_is_not_written_while_unlicensed_and_a_stale_one_admits_nobody_after_the_lift(
    sync: _Sync,
) -> None:
    """bob authenticated the connector as a source account (svc) that reads m1, so he reads m1 through it. Unlicensed,
    the source says he is now authenticated as himself (the link should go) and later as another account: neither
    write happens, and the limit hides m1. The licensed full sync removes the link: after the lift bob reads nothing."""
    from app.models.permission import EntityType, Permission, PermissionType

    svc = f"svc-{sync.connector_id}"
    try:
        await sync.graph.batch_upsert_nodes([{"id": sync.org_id, "isActive": True, "accountType": "enterprise",   # the link
                                              "createdAtTimestamp": sync.now, "updatedAtTimestamp": sync.now}],  # adds an app user
                                            collection=CollectionNames.ORGS.value)
        await sync.graph.batch_upsert_nodes(
            [{"id": svc, "userId": svc, "orgId": sync.org_id, "email": f"{svc}@example.com", "isActive": True,
              "createdAtTimestamp": sync.now, "updatedAtTimestamp": sync.now}],
            collection=CollectionNames.USERS.value,
        )
        links = CollectionNames.AUTHENTICATED_AS.value

        async def link_targets() -> list[str]:
            return [e["_to"] for e in await sync.graph.get_edges_from_node(f"{CollectionNames.USERS.value}/{sync.bob}", links) or []]

        async def stored_links() -> int:
            return len(await link_targets())

        def source(authenticated_as: str):  # noqa: ANN202
            async def script(s: _Sync) -> None:
                await s.processor.link_authenticator_to_source_user(
                    s.connector_id, s.bob, f"{authenticated_as}@example.com", authenticated_as, Connectors.SLACK_WORKSPACE,
                    presence=Presence.UNKNOWN,
                )
                # The grants name the account's id as well as its address, as a connector's do: with the connector's
                # accounts kept as SourceAccount nodes the link reaches the account, and only a grant naming its id is
                # written there (one naming only the address stays with the PipesHub user of that address).
                await s.processor.on_new_record_groups([s.channel(readers=())])
                await s.processor.on_new_records([
                    (s.message(n, inherit=False)[0],
                     [Permission(email=f"{u}@example.com", external_id=u, entity_type=EntityType.USER, type=PermissionType.READ)
                      for u in (s.alice, svc)])
                    for n in NAMES
                ])
            return script

        _licence(sync.processor, LICENSED)
        sync.processor.config_service.list_keys_in_directory = AsyncMock(return_value=[])   # no one listed: bob may be linked
        await source(svc)(sync)
        assert await stored_links() == 1
        (svc_target,) = await link_targets()     # svc's user, or its SourceAccount node where the connector keeps them
        assert await _readable(sync, sync.bob) == set(NAMES), "through the source account's grants"

        _licence(sync.processor, UNLICENSED)
        await _run(sync, source(sync.bob))
        assert await stored_links() == 1, "not removed while unlicensed: left as stored"
        assert await _readable(sync, sync.bob) == set(), "and the limit hides what it reaches"
        await sync.processor.link_authenticator_to_source_user(
            sync.connector_id, sync.bob, f"{sync.alice}@example.com", sync.alice, Connectors.SLACK_WORKSPACE,
            presence=Presence.UNKNOWN,
        )
        assert await stored_links() == 1, "no new link while unlicensed"

        _licence(sync.processor, LICENSED)
        await _run(sync, source(sync.bob))
        assert await _limit(sync) is None
        # bob signed in as himself: no link to svc is left. With accounts kept as nodes he is linked to his own account,
        # which holds no grant here.
        assert svc_target not in await link_targets()
        if os.environ.get("PERM_SOURCE_ACCOUNTS") != "1":
            assert await stored_links() == 0
        assert await _readable(sync, sync.bob) == set(), "the stale link admits nobody after the lift"
    finally:  # the fixture's cleanup removes neither the org nor svc
        await sync.graph.delete_nodes_and_edges([svc], CollectionNames.USERS.value)
        await sync.graph.delete_nodes_and_edges([sync.org_id], CollectionNames.ORGS.value)


async def a_connector_that_names_another_org_is_in_no_list(graph: object, org_id: str, creator: tuple[str, str], other: tuple[str, str]) -> None:
    """``orgId`` decides whose an app is. An org links five: "own" (limited to its creator) and "ownPersonal" name it, "blank" names no
    org, and "foreignOpen" and "foreignLimited" (limited to the same creator) name another, as "foreignPersonal" does. Both people hold a link to every
    team one. No list shows a foreign one to anybody, an admin included, no total counts it, its detail page is not this org's and the gate does
    not open. ``creator`` and ``other`` are (graph key, userId) of two people of the org."""
    run = uuid.uuid4().hex[:10]
    now = get_epoch_timestamp_in_ms()
    stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
    elsewhere = uuid.uuid4().hex[:24]
    shapes = {
        "own": ("team", org_id, "CREATOR"), "ownPersonal": ("personal", org_id, None), "blank": ("team", None, None),
        "foreignOpen": ("team", elsewhere, None), "foreignLimited": ("team", elsewhere, "CREATOR"), "foreignPersonal": ("personal", elsewhere, None),
    }
    ids = {name: f"{name}-{run}" for name in shapes}
    names = {app_id: name for name, app_id in ids.items()}
    try:
        await graph.batch_upsert_nodes([{"id": org_id, "isActive": True, "accountType": "enterprise", **stamps}], collection=CollectionNames.ORGS.value)
        assert await graph.batch_upsert_nodes(
            [{"id": ids[name], "name": ids[name], "type": Connectors.SLACK_WORKSPACE.value, "appGroup": "Slack", "scope": scope, "isActive": True,
              "createdBy": creator[1], **({"orgId": org} if org else {}), **({"accessLimit": limit} if limit else {}), **stamps}
             for name, (scope, org, limit) in shapes.items()],
            collection=CollectionNames.APPS.value,
        )
        await graph.batch_create_edges(
            [{"from_id": org_id, "from_collection": CollectionNames.ORGS.value, "to_id": app_id, "to_collection": CollectionNames.APPS.value,
              "createdAtTimestamp": now} for app_id in names],
            collection=CollectionNames.ORG_APP_RELATION.value,
        )
        await graph.batch_create_edges(
            [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": ids[name], "to_collection": CollectionNames.APPS.value,
              "syncState": "NOT_STARTED", "lastSyncUpdate": now, **stamps}
             for key, _ in (creator, other) for name, (scope, _org, _limit) in shapes.items() if scope == "team"],
            collection=CollectionNames.USER_APP_RELATION.value,
        )

        async def listed(user_id: str, scope: str | None, *, is_admin: bool) -> set[str]:
            rows, total = await graph.get_filtered_connector_instances(
                CollectionNames.APPS.value, CollectionNames.ORG_APP_RELATION.value, org_id, user_id, scope=scope, search=run,
                limit=50, is_admin=is_admin, raise_on_error=True)
            found = {names[r.get("_key") or r.get("id")] for r in rows}
            assert total == len(rows) == len(found), "the total counts the rows"
            return found

        team = {"own", "blank"}
        for (_, user_id), member_team, personal in ((creator, team, {"ownPersonal"}), (other, {"blank"}, set())):
            assert await listed(user_id, "team", is_admin=False) == member_team, user_id
            assert await listed(user_id, None, is_admin=False) == member_team | personal, user_id
            assert await listed(user_id, "team", is_admin=True) == team, user_id
            assert await listed(user_id, None, is_admin=True) == team | personal, user_id
            for is_admin in (False, True):
                assert await listed(user_id, "personal", is_admin=is_admin) == personal, user_id
            for limited, want in ((True, member_team | personal), (False, team | personal)):
                rows = await graph.get_user_connector_instances(
                    CollectionNames.APPS.value, user_id, org_id, "team", "personal", apply_access_limit=limited, raise_on_error=True)
                assert {names[k] for r in rows if (k := r.get("_key") or r.get("id")) in names} == want, (user_id, limited)

        foreign = {ids[name] for name in shapes if name.startswith("foreign")}
        for key, user_id in (creator, other):
            gated = {a.get("_key") or a.get("id") for a in await graph.get_gated_apps(key, org_id)}
            assert not gated & foreign, user_id
            assert (ids["own"] in gated) == (key == creator[0]), user_id

        container = MagicMock()
        container.logger.return_value = logger
        container.data_store = AsyncMock(return_value=GraphDataStore(logger, graph))
        registry = ConnectorRegistry(container)
        for name in shapes:
            app = await graph.get_document(ids[name], CollectionNames.APPS.value)
            assert await registry.belongs_to_org(app, org_id) == (not name.startswith("foreign")), name

        mine = {"own", "ownPersonal", "blank"}
        assert {names[k] for a in await graph.get_org_apps(org_id, raise_on_error=True) if (k := a.get("_key") or a.get("id")) in names} == mine
        assert {names[a.get("_key") or a.get("id")] for a in await graph.get_org_apps(org_id, active_only=False, app_ids=list(names))} == mine
        # A foreign one does not take a name in this org.
        for name in ("own", "blank", "foreignOpen", "foreignLimited"):
            taken = not name.startswith("foreign")
            assert await graph.check_connector_name_exists(CollectionNames.APPS.value, ids[name], "team", org_id, creator[1]) == taken, name
            assert await graph.check_connector_name_uniqueness(
                ids[name], "team", org_id, creator[1], CollectionNames.APPS.value, CollectionNames.ORG_APP_RELATION.value) == (not taken), name
        publications = KnowledgePublications(graph, None)
        for name in shapes:
            assert (await publications.container(org_id, f"apps/{ids[name]}") is not None) == (name in mine), name
    finally:
        await graph.delete_nodes_and_edges(list(names), CollectionNames.APPS.value)


async def test_a_connector_that_names_another_org_is_in_no_list(sync: _Sync) -> None:
    try:
        await a_connector_that_names_another_org_is_in_no_list(sync.graph, sync.org_id, (sync.alice, sync.alice), (sync.bob, sync.bob))
    finally:
        await sync.graph.delete_nodes_and_edges([sync.org_id], CollectionNames.ORGS.value)


async def test_a_gated_connectors_empty_grants_keep_the_stored_ones_and_the_limit_still_hides_them(sync: _Sync) -> None:
    """The connector PRs answer a gated read with empty grants (None means "could not read" there); unlicensed, the
    processor keeps what is stored for both a group and a record, and the limit hides it. Licensed, the source's
    real grants replace them at the lift."""
    async def first(s: _Sync) -> None:
        await s.processor.on_new_record_groups([s.channel(readers=(s.alice, s.bob))])
        await s.processor.on_new_records([s.message(n, readers=(s.alice, s.bob), inherit=False) for n in NAMES])

    await first(sync)
    assert await _readable(sync, sync.bob) == set(NAMES)
    channel_id = (await sync.graph.get_record_group_by_external_id(sync.connector_id, f"C-{sync.connector_id}")).id

    async def gated_answers(s: _Sync) -> None:
        await s.processor.on_new_record_groups([(s.channel(readers=())[0], [])])
        await s.processor.on_new_records([s.message(n, readers=(), inherit=False) for n in NAMES])

    _licence(sync.processor, UNLICENSED)
    await _run(sync, gated_answers)
    assert (await sync.links(RECORD_GROUPS, channel_id))["grants"] == 2, "the group's grants, kept"
    assert (await sync.links(RECORDS, await sync.record_id("m1")))["grants"] == 2, "the record's grants, kept"
    assert await _readable(sync, sync.bob) == set(), "and hidden by the limit"

    _licence(sync.processor, LICENSED)
    await _run(sync, _source({"m1": (sync.alice,), "m2": (sync.alice, sync.bob), "m3": (sync.alice,)}))
    assert await _limit(sync) is None
    assert await _readable(sync, sync.bob) == {"m2"}


# --- 14. an old run's end of run limits over a licensed new owner: the watcher heals it ---------------------------

async def test_an_old_runs_finalizer_that_limits_over_a_licensed_new_owner_is_lifted_by_the_full_sync_the_watcher_queues(
    sync: _Sync,
) -> None:
    """Fail closed, then heal. The old run's licence lapsed, its first-skip limit failed and it lost its lease; a
    licensed new owner, which found no limit at its start, finished; the old run's finalizer then stores CREATOR.
    The watcher, already settled, looks again and queues a full sync, and that sync lifts the limit. From the
    moment the limit is stored until the lift, bob reads nothing."""
    from app.connectors.core.sync.run_context import (
        close_permission_skip_scope,
        open_permission_skip_scope,
        reset_run_sync_id,
        set_run_sync_id,
    )
    from app.connectors.core.sync.sync_coordinator import SyncLease
    from app.connectors.core.sync.sync_runner import _finalize

    await _synced_before_the_upgrade(sync)
    source = _source({"m1": (sync.alice,), "m2": (sync.alice, sync.bob), "m3": (sync.alice,)})

    async def status() -> object:
        return (await _app_doc(sync)).get("status")

    drain = AsyncMock(return_value=[])
    passes = MagicMock(wraps=licence_lift.take_limited)          # each pass starts with it: two starts, one pass ended

    async def first_pass_ended() -> bool:
        return passes.call_count >= 2

    try:
        with await _only_this_org(sync), patch.object(licence_lift, "drain_queued_syncs", drain), \
                patch.object(licence_lift, "take_limited", passes):
            watcher = asyncio.create_task(licence_lift.watch_licence(
                MagicMock(get_config=AsyncMock(return_value=LICENSED)), sync.graph, logger, 0.05,
            ))
            try:
                await _until(first_pass_ended, True)
                drain.assert_not_awaited()                       # settled: nothing limited

                old = sync.processor
                _licence(old, LICENSED)
                assert await old.apply_licence_gate(sync.connector_id, full_sync=False) is False
                _licence(old, UNLICENSED)
                # Inside the old run, as run_sync_task opens it: only a run's skip is owed by its finalizer.
                run_token, skip_token = set_run_sync_id("old"), open_permission_skip_scope()
                try:
                    with patch.object(old, "limit_unlicensed", AsyncMock(side_effect=ConnectionError("refused"))), \
                            pytest.raises(ConnectionError):
                        await old.on_new_records([sync.message("m1", readers=(sync.alice,), inherit=False)])
                finally:
                    close_permission_skip_scope(skip_token)
                    reset_run_sync_id(run_token)
                lease = SyncLease(sync.connector_id, "old", 1)
                lease.lost.set()

                _restart(sync, LICENSED)                         # the new owner
                await _run(sync, source)
                assert await _limit(sync) is None and await _readable(sync, sync.bob) == {"m2"}

                await _finalize(sync.graph, logger, sync.connector_id, lease, AsyncMock(), access_gate=old)
                assert await _limit(sync) == "CREATOR", "fail closed"
                assert await _readable(sync, sync.bob) == set()

                await _until(status, AppStatus.QUEUED.value)
                assert (await _app_doc(sync)).get(ConnectorStateKeys.PENDING_FULL_SYNC) is True
                assert await _readable(sync, sync.bob) == set(), "still nothing while queued"
            finally:
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher
        await sync.graph.update_node(sync.connector_id, CollectionNames.APPS.value, {"status": AppStatus.IDLE.value})
        await _run(sync, source)                                 # the queued full sync, licensed
        assert await _limit(sync) is None, "healed"
        assert await _readable(sync, sync.bob) == {"m2"}
    finally:
        await sync.graph.delete_nodes_and_edges([sync.org_id], CollectionNames.ORGS.value)


async def test_erasing_an_org_leaves_a_connector_that_names_another_org_in_place(sync: _Sync, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The org links four of its own (the fixture's connector, a collection that names it, a connector and a collection that name no org) and a
    connector and a collection, with a file, that name another org. Its delete stops its own connectors only, and its erase deletes its own
    connectors and collections only."""
    graph, org_id, now = sync.graph, sync.org_id, sync.now
    run, elsewhere = uuid.uuid4().hex[:10], uuid.uuid4().hex[:24]
    kb = Connectors.KNOWLEDGE_BASE.value
    own_kb, blank_kb, foreign_kb, blank, foreign = (f"{name}-{run}" for name in ("ownKb", "blankKb", "foreignKb", "blank", "foreign"))
    file = f"file-{run}"
    stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
    deleted: list[str] = []
    released: list[str] = []

    async def finish_delete(_org: str, kb_id: str) -> dict:
        deleted.append(kb_id)
        await graph.delete_nodes_and_edges([kb_id], CollectionNames.APPS.value)
        return {"success": True}

    async def release_storage(kb_id: str) -> bool:
        released.append(kb_id)
        return True

    async def left() -> set[str]:
        return {k for k in (sync.connector_id, own_kb, blank_kb, foreign_kb, blank, foreign) if await graph.get_document(k, CollectionNames.APPS.value)}

    monkeypatch.setattr(org_purge, "delete_org_vectors", AsyncMock())
    monkeypatch.setattr(org_purge, "count_org_vectors", AsyncMock(return_value=0))
    kb_service = MagicMock(_mark_deleting=AsyncMock(return_value=("ACTIVE",)), finish_delete=AsyncMock(side_effect=finish_delete))
    request_connector_delete = AsyncMock()
    deps = org_purge.OrgPurgeDeps(
        logger=logger, graph=graph, config_service=InMemoryConfigService(), kb_service=kb_service, release_storage=release_storage,
        registry=MagicMock(), vector_db=MagicMock(), entity_store=None, purge_paid_results=AsyncMock(),
        request_connector_delete=request_connector_delete, remove_org_kv=AsyncMock(), local_repo_base=tmp_path,
    )
    try:
        assert await graph.batch_upsert_nodes(
            [{"id": key, "name": key, "type": kind, "appGroup": kind, "scope": "team", "isActive": True, "createdBy": sync.alice,
              **({"orgId": org} if org else {}), **stamps}
             for key, kind, org in ((own_kb, kb, org_id), (blank_kb, kb, None), (foreign_kb, kb, elsewhere),
                                    (blank, Connectors.SLACK_WORKSPACE.value, None), (foreign, Connectors.SLACK_WORKSPACE.value, elsewhere))],
            collection=CollectionNames.APPS.value,
        )
        await graph.batch_upsert_nodes([{"id": org_id, "isActive": False, "accountType": "enterprise", **stamps}], collection=CollectionNames.ORGS.value)
        await graph.batch_create_edges(
            [{"from_id": org_id, "from_collection": CollectionNames.ORGS.value, "to_id": key, "to_collection": CollectionNames.APPS.value,
              "createdAtTimestamp": now} for key in (sync.connector_id, own_kb, blank_kb, foreign_kb, blank, foreign)],
            collection=CollectionNames.ORG_APP_RELATION.value,
        )
        await graph.batch_upsert_nodes(
            [{"id": file, "orgId": elsewhere, "recordName": file, "externalRecordId": file, "recordType": "FILE", "origin": "UPLOAD",
              "connectorId": foreign_kb, "connectorName": kb, "version": 0, "indexingStatus": "COMPLETED", **stamps}],
            collection=RECORDS,
        )

        container = MagicMock()
        container.messaging_producer = AsyncMock()
        assert await EntityEventService(logger, graph, container)._disable_org_connectors(org_id) == 2
        assert {c.kwargs["key"] for c in container.messaging_producer.send_message.await_args_list} == {sync.connector_id, blank}

        first = await org_purge.purge_org(deps, org_id, dry_run=False)
        assert (first["state"], first.get("reason")) == ("busy", "connectors"), first
        assert {c.args[1].get("_key") or c.args[1].get("id") for c in request_connector_delete.await_args_list} == {sync.connector_id, blank}

        await graph.delete_nodes_and_edges([sync.connector_id, blank], CollectionNames.APPS.value)      # what the requested deletes do
        assert await left() == {own_kb, blank_kb, foreign_kb, foreign}
        done = await org_purge.purge_org(deps, org_id, dry_run=False)
        assert done["state"] == "done", done
        assert set(deleted) == set(released) == {own_kb, blank_kb}
        if not type(graph).__module__.startswith("app.services.graph_db.postgres"):
            # PostgreSQL keeps a node in the partition of the org that stored it, which the erase empties.
            assert await left() == {foreign_kb, foreign}
            assert await graph.get_document(file, RECORDS) is not None
    finally:
        await graph.delete_nodes_and_edges([file], RECORDS)
        await graph.delete_nodes_and_edges([own_kb, blank_kb, foreign_kb, blank, foreign], CollectionNames.APPS.value)
        await graph.delete_nodes_and_edges([org_id], CollectionNames.ORGS.value)


# PostgreSQL keeps each org's connectors and links in the org's own partition, so two orgs cannot link one there.
@pytest.mark.parametrize("sync", ["neo4j", "arango"], indirect=True)
@pytest.mark.parametrize("in_graph", [False, True], ids=["connector-deletes", "graph-only"])
async def test_erasing_an_org_leaves_what_names_no_org_and_another_org_links_too(
    sync: _Sync, in_graph: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connector and a collection that name no org, linked by the erased org and another one, stay with all they hold and become nobody's: the
    other org, whose link is then the only one, neither lists nor runs them. Those that only the erased org links go, also when a pass that stopped part way had removed their link."""
    graph, org_id, now = sync.graph, sync.org_id, sync.now
    run, kb, slack = uuid.uuid4().hex[:10], Connectors.KNOWLEDGE_BASE.value, Connectors.SLACK_WORKSPACE.value
    other = f"org-other-{run}"
    apps, orgs, links = CollectionNames.APPS.value, CollectionNames.ORGS.value, CollectionNames.ORG_APP_RELATION.value
    roles = CollectionNames.ROLES.value
    shared, shared_kb, own, own_kb = (f"{name}-{run}" for name in ("shared", "sharedKb", "own", "ownKb"))
    stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
    connectors = {shared: slack, own: slack}

    async def erase_app(key: str) -> None:
        await graph.delete_nodes_and_edges([f"role-{key}"], roles)
        await graph.delete_nodes_and_edges([key], apps)

    async def finish_delete(_org: str, kb_id: str) -> dict:
        await erase_app(kb_id)
        return {"success": True}

    monkeypatch.setattr(org_purge, "delete_org_vectors", AsyncMock())
    monkeypatch.setattr(org_purge, "count_org_vectors", AsyncMock(return_value=0))
    paid = AsyncMock(side_effect=[RuntimeError("stopped part way"), None])
    requested = AsyncMock()
    kb_service = MagicMock(_mark_deleting=AsyncMock(return_value=("ACTIVE",)), finish_delete=AsyncMock(side_effect=finish_delete))
    deps = org_purge.OrgPurgeDeps(
        logger=logger, graph=graph, config_service=InMemoryConfigService(), kb_service=kb_service, release_storage=AsyncMock(return_value=True),
        registry=MagicMock(), vector_db=MagicMock(), entity_store=None, purge_paid_results=paid,
        request_connector_delete=requested, remove_org_kv=AsyncMock(), local_repo_base=tmp_path,
    )
    keys = (shared, shared_kb, own, own_kb)
    try:
        assert await graph.batch_upsert_nodes(
            [{"id": key, "name": key, "type": connectors.get(key, kb), "appGroup": connectors.get(key, kb), "scope": "team", "isActive": True,
              "createdBy": sync.alice, **stamps} for key in keys], collection=apps,
        )
        await graph.batch_upsert_nodes([{"id": org_id, "isActive": False, "accountType": "enterprise", **stamps},
                                        {"id": other, "isActive": True, "accountType": "enterprise", **stamps}], collection=orgs)
        await graph.batch_create_edges(
            [{"from_id": org, "from_collection": orgs, "to_id": key, "to_collection": apps, "createdAtTimestamp": now}
             for org, linked in ((org_id, (sync.connector_id, *keys)), (other, (shared, shared_kb))) for key in linked], collection=links,
        )
        await graph.batch_upsert_nodes(
            [{"id": f"{org}-{key}", "orgId": org, "recordName": key, "externalRecordId": f"{org}-{key}", "recordType": "FILE", "origin": "UPLOAD",
              "connectorId": key, "connectorName": connectors.get(key, kb), "version": 0, "indexingStatus": "COMPLETED", **stamps}
             for org, held in ((other, (shared, shared_kb)), (org_id, (shared, own))) for key in held], collection=RECORDS,
        )
        # Names its connector only, never an org.
        await graph.batch_upsert_nodes(
            [{"id": f"role-{key}", "name": key, "externalRoleId": key, "connectorId": key, "connectorName": connectors.get(key, kb), **stamps}
             for key in keys], collection=roles,
        )

        for key in keys:
            doc = await graph.get_document(key, apps)
            both = key in (shared, shared_kb)
            assert await held_by_another_org(graph, key, doc, org_id) is both
            assert await org_id_from_app_edge(graph, key, raise_on_error=True) == (None if both else org_id)

        container = MagicMock()
        container.messaging_producer = AsyncMock()
        await EntityEventService(logger, graph, container)._disable_org_connectors(org_id)
        assert {c.kwargs["key"] for c in container.messaging_producer.send_message.await_args_list} == {sync.connector_id, own}

        if not in_graph:
            first = await org_purge.purge_org(deps, org_id, dry_run=False)
            assert (first["state"], first.get("reason")) == ("busy", "connectors"), first
            assert {c.args[1].get("_key") or c.args[1].get("id") for c in requested.await_args_list} == {sync.connector_id, own}
            await erase_app(sync.connector_id)
        stopped = await org_purge.purge_org(deps, org_id, dry_run=False, connectors_in_graph=True)
        assert stopped["state"] == "failed", stopped
        await graph.delete_edge(org_id, orgs, own, apps, links)
        done = await org_purge.purge_org(deps, org_id, dry_run=False, connectors_in_graph=in_graph)
        assert done["state"] == "done", done

        for key in (own, own_kb):
            assert await graph.get_document(key, apps) is None and await graph.get_document(f"role-{key}", roles) is None
        assert await graph.get_document(f"{org_id}-{own}", RECORDS) is None and await graph.get_document(f"{org_id}-{shared}", RECORDS) is None
        for key in (shared, shared_kb):
            left = await graph.get_document(key, apps)
            assert left is not None and left["isActive"] is True and left.get("status") != "DELETING" and left["orgId"] == NOBODYS_ORG
            assert await held_by_another_org(graph, key, left, other)
            assert await graph.get_document(f"{other}-{key}", RECORDS) is not None
            assert await graph.get_document(f"role-{key}", roles) is not None
            assert await graph.get_org_apps(other, active_only=False, raise_on_error=True) == []
    finally:
        await graph.delete_nodes_and_edges([f"{org}-{key}" for org in (other, org_id) for key in keys], RECORDS)
        await graph.delete_nodes_and_edges([f"role-{key}" for key in keys], roles)
        await graph.delete_nodes_and_edges([*keys], apps)
        await graph.delete_nodes_and_edges([org_id, other], orgs)
