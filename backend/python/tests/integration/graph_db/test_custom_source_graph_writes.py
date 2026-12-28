"""``custom_source.graph_writes`` on each graph store, read back through the product's own access check.

Environment: NEO4J_IT_URI, ARANGO_IT_URL (see ``tests/integration/real_graph.py``), PG_CORE_URL (a migrated database).
"""
from __future__ import annotations

import inspect
import logging
import os
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import (
    Connectors,
    OriginTypes,
    PermissionModel,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.permission_sync_gate import (
    OPEN_CONNECTOR_TYPES,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.registry.connector_registry import _org_app_edge
from app.connectors.sources.custom_source import graph_writes as gw
from app.connectors.sources.custom_source.model import AccessWrite, Grant
from app.core.org_context import for_org
from app.models.entities import (
    AppUserGroup,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
ARANGO_DB = "custom_source_graph_writes_it"
logger = logging.getLogger("custom-source-graph-writes")


async def _connect(store: str, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    if store == "postgres":
        if not os.environ.get("PG_CORE_URL"):
            pytest.fail("PG_CORE_URL is not set") if os.environ.get("PCC_GATE") == "1" else pytest.skip("PG_CORE_URL is not set")
        from app.core.db import DbConfig, KernelDB
        from app.services.graph_db.postgres.provider import PostgresGraphProvider

        monkeypatch.setenv("PG_KG_SHADOW_SAMPLE", "0")
        monkeypatch.setenv("PG_KG_GUARD", "strict")     # a provider method that writes the graph and is not classified fails
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        provider = PostgresGraphProvider(logger, db)
        assert await provider.connect()
        return provider
    try:
        return await (connect_neo4j(logger, monkeypatch) if store == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(store, exc)


async def _disconnect(provider: Any) -> None:  # noqa: ANN401
    """The end of ``_connect``. PostgreSQL's ``disconnect`` leaves the pool to whoever started it: left open, each case would
    hold its connections until the whole run ends."""
    try:
        await provider.disconnect()
    finally:
        if db := getattr(provider, "_db", None):
            await db.close()


class World:
    """One org with two sources and three people who may open the first."""

    def __init__(self, provider: Any) -> None:  # noqa: ANN401
        tag = uuid.uuid4().hex[:8]
        self.provider = provider
        self.org = uuid.uuid4().hex[:24]
        self.conn, self.other_conn = f"cs-{tag}", f"cs2-{tag}"
        self.people = {name: (f"u-{name}-{tag}", f"uid-{name}-{tag}") for name in ("ann", "bob", "cat")}
        self.processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, provider), MagicMock())
        self.processor.org_id = self.org
        self.made: dict[str, set[str]] = {C.RECORDS.value: set(), C.RECORD_GROUPS.value: set(), C.GROUPS.value: set()}

    async def seed(self) -> None:
        now = 1
        await self.provider.batch_upsert_nodes(
            [{"_key": self.org, "id": self.org, "name": "cs", "accountType": "enterprise", "isActive": True}], C.ORGS.value)
        await self.provider.batch_upsert_nodes(
            [{"_key": c, "id": c, "orgId": self.org, "name": c, "type": Connectors.WEB.value, "appGroup": "Web", "scope": "team",
              "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now} for c in (self.conn, self.other_conn)],
            C.APPS.value)
        # A search may read only the connectors the organization owns.
        await self.provider.batch_create_edges(
            [_org_app_edge(self.org, c, now) for c in (self.conn, self.other_conn)], C.ORG_APP_RELATION.value)
        await self.provider.batch_upsert_nodes(
            [{"_key": k, "id": k, "userId": u, "orgId": self.org, "email": f"{n}@x.io", "isActive": True,
              "createdAtTimestamp": now, "updatedAtTimestamp": now} for n, (k, u) in self.people.items()], C.USERS.value)
        for key, _ in self.people.values():
            link = {"from_id": key, "from_collection": C.USERS.value, "createdAtTimestamp": now, "updatedAtTimestamp": now}
            await self.provider.batch_create_edges(
                [{**link, "to_id": self.org, "to_collection": C.ORGS.value, "entityType": "ORGANIZATION"}], C.BELONGS_TO.value)
            await self.provider.batch_create_edges(
                [{**link, "to_id": self.conn, "to_collection": C.APPS.value, "syncState": "COMPLETED",
                  "lastSyncUpdate": now}], C.USER_APP_RELATION.value)

    async def open_doors(self) -> None:
        """What everybody was given counts, as after the pass over the organization (``custom_source/doors.py``)."""
        await self.provider.batch_update_nodes(
            [{"_key": k, "id": k, "pushOpenFor": u} for k, u in self.people.values()], C.USERS.value)

    async def clean(self) -> None:
        keys = {**self.made, C.APPS.value: {self.conn, self.other_conn},
                C.USERS.value: {k for k, _ in self.people.values()}, C.ORGS.value: {self.org}}
        for collection, ids in keys.items():
            if ids:
                await self.provider.delete_nodes_and_edges(sorted(ids), collection)

    async def listing_ready(self) -> None:
        """PostgreSQL lists a connector only once it is copied into its typed tables."""
        db = getattr(self.provider, "_db", None)
        if db is None:
            return
        from app.services.graph_db.postgres.kg import backfill
        from app.services.graph_db.postgres.kg.drainer import drain_org

        await drain_org(db, self.org)
        for scope in (None, self.conn):
            await backfill.backfill_scope(db, self.org, scope)

    async def write(self, work: Any) -> Any:  # noqa: ANN401
        async with self.processor.write_transaction() as tx:
            return await work(tx)

    def node(self, entity: str, id_: str) -> gw.Node:
        return gw.Node(self.org, self.conn, entity, id_)

    def user(self, name: str, address: str | None = None) -> gw.Holder:
        return gw.Holder(Grant("user", email=address or f"{name}@x.io"), self.people[name][0], C.USERS.value)

    def record(self, id_: str, title: str = "t", conn: str | None = None) -> FileRecord:
        self.made[C.RECORDS.value].add(id_)
        return FileRecord(
            id=id_, org_id=self.org, record_name=title, record_type=RecordType.FILE, external_record_id=f"x-{id_}",
            version=0, origin=OriginTypes.CONNECTOR, connector_name=Connectors.WEB, connector_id=conn or self.conn,
            is_file=True, mime_type="text/plain")

    def group(self, id_: str, **more: Any) -> RecordGroup:  # noqa: ANN401
        self.made[C.RECORD_GROUPS.value].add(id_)
        return RecordGroup(
            id=id_, org_id=self.org, name=id_, external_group_id=f"x-{id_}", connector_name=Connectors.WEB,
            connector_id=self.conn, group_type=RecordGroupType.PROJECT, **more)

    async def container(self, id_: str, *readers: str, above: str | None = None) -> str:
        async def work(tx: Any) -> None:  # noqa: ANN401
            await gw.put_container(tx, self.group(id_), parent_id=above)
            await gw.replace_access(
                tx, self.node("container", id_), AccessWrite("parent" if above else "none", "any"),
                holders=[self.user(n) for n in readers], above_id=above)
        await self.write(work)
        return id_

    async def item(
        self, id_: str, container: str | None, *readers: str, parent: str | None = None, inherit: str = "none",
        combine: str = "any",
    ) -> str:
        above = {"container": container, "parent": parent, "none": None}[inherit]

        async def work(tx: Any) -> None:  # noqa: ANN401
            await gw.put_item(tx, self.record(id_), container_id=container, parent_id=parent)
            await gw.replace_access(
                tx, self.node("item", id_), AccessWrite(inherit, combine),
                holders=[self.user(n) for n in readers], above_id=above)
        await self.write(work)
        return id_

    async def readers(self, id_: str) -> set[str]:
        out = set()
        for name, (key, _) in self.people.items():
            if id_ in (await self.provider.check_access(key, self.org, node_ids=[id_])).node_ids:
                out.add(name)
        return out

    async def page(self, container: str, name: str = "ann") -> list[str]:
        """What a person sees on a container's own page."""
        await self.listing_ready()
        key = self.people[name][0]
        access = await self.provider.get_knowledge_hub_access_v3(key, self.org)
        found = await self.provider.get_knowledge_hub_connector_page_v3(
            "", self.org, access["grantee_ids"], access["gated_app_ids"], user_key=key,
            start_id=container, start_type="recordGroup", include_scope=True, flatten=False, limit=50)
        return sorted(r["id"] for r in found["rows"])

    async def targets(self, collection: str, id_: str, edges: str) -> list[str]:
        found = await self.provider.get_edges_from_node(f"{collection}/{id_}", edges, raise_on_error=True)
        return sorted(gw._end(e, "to")[1] for e in found)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def w(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    provider = await _connect(request.param, monkeypatch)
    world = World(provider)
    with for_org(world.org, job="custom-source-test"):
        await world.seed()
        try:
            yield world
        finally:
            try:
                await world.clean()
            finally:
                await _disconnect(provider)


def ids(w: World, *names: str) -> list[str]:
    return [f"{name}-{w.conn}" for name in names]


async def test_a_source_of_this_world_belongs_to_its_organization(w: World) -> None:
    """As one that is made does. Without it a search may find nothing for anybody, and "nobody finds it" proves nothing."""
    for source in (w.conn, w.other_conn):
        assert await w.provider.get_edge(w.org, C.ORGS.value, source, C.APPS.value, C.ORG_APP_RELATION.value), source


async def test_item_that_inherits_from_the_container_is_also_on_its_page(w: World) -> None:
    box, up, low = ids(w, "box", "up", "low")
    await w.container(box, "ann")
    await w.item(up, box, inherit="container")
    await w.item(low, box, parent=up, inherit="container")
    assert await w.targets(C.RECORDS.value, low, C.BELONGS_TO.value) == sorted([box, w.org])
    above = await w.provider.get_edges_to_node(f"records/{low}", C.NODE_RELATIONS.value, raise_on_error=True)
    assert sorted(gw._end(e, "from")[1] for e in above) == [box, up]
    assert await w.readers(low) == {"ann"}
    key = w.people["ann"][0]
    await w.listing_ready()
    access = await w.provider.get_knowledge_hub_access_v3(key, w.org)
    page = await w.provider.get_knowledge_hub_connector_page_v3(
        w.conn, w.org, access["grantee_ids"], access["gated_app_ids"], user_key=key)
    assert [r["id"] for r in page["rows"]].count(low) == 1
    # It inherits from the container, so it is on the container's own page too.
    assert await w.page(box) == [low, up]


async def test_title_change_keeps_parent_and_grant(w: World) -> None:
    box, doc = ids(w, "box", "doc")
    await w.container(box, "ann", "bob")
    await w.item(doc, box, "bob", "cat", inherit="container", combine="all")
    assert await w.readers(doc) == {"bob"}

    async def retitle(tx: Any) -> bool:  # noqa: ANN401
        return await gw.put_item(tx, w.record(doc, "new title"), container_id=box, parent_id=None)

    assert await w.write(retitle) is False
    assert await w.readers(doc) == {"bob"}
    assert await w.targets(C.RECORDS.value, doc, C.INHERIT_PERMISSIONS.value) == [box]


async def test_all_with_nothing_to_inherit_means_nobody(w: World) -> None:
    box, doc, sub = ids(w, "box", "doc", "sub")
    await w.container(box, "ann")
    await w.item(doc, box, "ann", "bob", inherit="none", combine="all")
    assert await w.readers(doc) == set()

    async def work(tx: Any) -> None:  # noqa: ANN401
        await gw.put_container(tx, w.group(sub), parent_id=box)
        await gw.replace_access(tx, w.node("container", sub), AccessWrite("none", "all"),
                                holders=[w.user("ann")], above_id=None)

    await w.write(work)
    assert await w.readers(sub) == set()


async def test_late_parent_never_opens_child_to_container(w: World) -> None:
    box, up, low = ids(w, "box", "up", "low")
    await w.container(box, "ann")

    async def stand_in(tx: Any) -> None:  # noqa: ANN401
        await gw.put_item(tx, w.record(up), container_id=None, parent_id=None)

    await w.write(stand_in)
    await w.item(low, box, "bob", parent=up, inherit="parent")
    assert await w.readers(up) == set()
    assert await w.readers(low) == {"bob"}


async def test_moving_an_item_drops_what_it_inherited(w: World) -> None:
    one, two, doc = ids(w, "one", "two", "doc")
    await w.container(one, "ann")
    await w.container(two, "bob")
    await w.item(doc, one, inherit="container")

    async def move(tx: Any) -> bool:  # noqa: ANN401
        return await gw.put_item(tx, w.record(doc), container_id=two, parent_id=None)

    assert await w.write(move) is True
    assert await w.readers(doc) == set()
    assert await w.targets(C.RECORDS.value, doc, C.BELONGS_TO.value) == sorted([two, w.org])


async def test_replacing_grants_reports_narrowing(w: World) -> None:
    box, doc = ids(w, "box", "doc")
    await w.container(box)
    await w.item(doc, box, "ann", "bob")

    async def replace(*names: str) -> bool:
        async def work(tx: Any) -> bool:  # noqa: ANN401
            return await gw.replace_access(tx, w.node("item", doc), AccessWrite("none", "any"),
                                           holders=[w.user(n) for n in names], above_id=None)
        return (await w.write(work)).narrowed

    assert await replace("ann", "bob", "cat") is False
    assert await replace("ann") is True
    assert await w.readers(doc) == {"ann"}


async def test_removing_an_address_takes_it_from_whoever_holds_it(w: World) -> None:
    box, doc = ids(w, "box", "doc")
    await w.container(box)
    await w.item(doc, box, "cat")

    async def give(tx: Any) -> None:  # noqa: ANN401
        # Ann was given access as dana@, an address that is not hers any more.
        await gw.change_access(tx, w.node("item", doc), add=[w.user("ann", "dana@x.io")], remove=[])

    await w.write(give)
    assert await w.readers(doc) == {"ann", "cat"}

    async def take(tx: Any) -> bool:  # noqa: ANN401
        return await gw.change_access(tx, w.node("item", doc), add=[w.user("bob", "dana@x.io")],
                                      remove=[Grant("user", email="dana@x.io")])

    assert (await w.write(take)).narrowed is True
    assert await w.readers(doc) == {"bob", "cat"}


async def test_a_person_an_item_names_without_a_name_is_not_named_by_address(w: World) -> None:
    """The writer stores a person with the address alone; neither the index of an item nor its rebuild may name them
    by it. A person it names keeps the name."""
    box, doc = ids(w, "box", "doc")
    await w.container(box)
    await w.item(doc, box, "ann")
    facts = {"people": [{"email": "zed@else.io", "role": "assignee"},
                        {"email": "yan@else.io", "role": "reporter", "name": "Yan"}]}
    await w.write(lambda tx: gw.put_facts(tx, w.record(doc), facts, node_id=str))

    indexed = AsyncMock(return_value=SimpleNamespace(failed=0))
    sink = SinkOrchestrator.__new__(SinkOrchestrator)
    sink.graph_provider, sink.logger = w.provider, logging.getLogger("custom-source-it")
    sink.entity_vector_store = SimpleNamespace(upsert_entities_batch=indexed)
    assert await sink._sync_record_linked_entities(doc, w.org, w.conn, None, RecordType.FILE.value) == 0
    assert [e.name for call in indexed.await_args_list for e in call.args[0]] == ["Yan"]

    rows = await w.provider.page_entity_index_source(C.PEOPLE.value, w.org, None, 10)
    assert sorted(r["name"] or "" for r in rows) == ["", "Yan"]


async def test_a_second_address_of_a_person_reports_the_one_it_overwrites(w: World) -> None:
    box, doc = ids(w, "box", "doc")
    await w.container(box)
    await w.item(doc, box, "ann")

    async def add(*addresses: str) -> tuple[str, ...]:
        async def work(tx: Any) -> gw.AccessChange:  # noqa: ANN401
            return await gw.change_access(tx, w.node("item", doc),
                                          add=[w.user("ann", a) for a in addresses], remove=[])
        return (await w.write(work)).replaced

    async def replace(*addresses: str) -> gw.AccessChange:
        async def work(tx: Any) -> gw.AccessChange:  # noqa: ANN401
            return await gw.replace_access(tx, w.node("item", doc), AccessWrite("none", "any"),
                                           holders=[w.user("ann", a) for a in addresses], above_id=None)
        return await w.write(work)

    assert await add("Ann@x.io") == ()
    assert await add("dana@x.io") == ("ann@x.io",)
    assert await replace("ann@x.io") == (False, ("dana@x.io",))
    # Two addresses of one person in one list: one edge, the other one is reported.
    both = await replace("ann@x.io", "dana@x.io")
    assert both == (False, ("ann@x.io",))
    async def stored(tx: Any) -> list[str | None]:  # noqa: ANN401
        return list((await gw.stored_grants(tx, w.node("item", doc))).values())

    assert await w.write(stored) == ["dana@x.io"]


async def test_group_members_read_what_the_group_is_granted(w: World) -> None:
    box, doc, team = ids(w, "box", "doc", "team")
    w.made[C.GROUPS.value].add(team)
    await w.container(box)
    await w.item(doc, box)
    holder = gw.Holder(Grant("group", id="team"), team, C.GROUPS.value)

    async def work(tx: Any) -> None:  # noqa: ANN401
        await gw.put_group_node(tx, AppUserGroup(
            id=team, org_id=w.org, name="team", app_name=Connectors.WEB, connector_id=w.conn, source_user_group_id="team"))
        await gw.replace_access(tx, w.node("group", team), AccessWrite("none", "any"),
                                holders=[w.user("ann")], above_id=None)
        await gw.replace_access(tx, w.node("item", doc), AccessWrite("none", "any"), holders=[holder], above_id=None)

    await w.write(work)
    assert await w.readers(doc) == {"ann"}

    async def take(tx: Any) -> None:  # noqa: ANN401
        await gw.change_access(tx, w.node("item", doc), add=[], remove=[Grant("group", id=team)])

    await w.write(take)
    assert await w.readers(doc) == set()


async def test_record_group_level_is_refused(w: World) -> None:
    [box] = ids(w, "box")

    async def work(tx: Any) -> None:  # noqa: ANN401
        await gw.put_container(tx, w.group(box, permission_model=PermissionModel.RECORD_GROUP_LEVEL), parent_id=None)

    with pytest.raises(gw.GraphWriteRefused):
        await w.write(work)


async def test_id_of_another_source_is_refused(w: World) -> None:
    box, doc = ids(w, "box", "doc")
    await w.container(box)
    await w.item(doc, box, "ann")

    async def steal(tx: Any) -> None:  # noqa: ANN401
        await gw.put_item(tx, w.record(doc, "taken", conn=w.other_conn), container_id=None, parent_id=None)

    async def delete(tx: Any) -> None:  # noqa: ANN401
        await gw.remove_nodes(tx, [gw.Node(w.org, w.other_conn, "item", doc)])

    async def borrow(tx: Any) -> None:  # noqa: ANN401
        await gw.put_item(tx, w.record(f"new-{doc}", conn=w.other_conn), container_id=box, parent_id=None)

    for work in (steal, delete, borrow):
        with pytest.raises(gw.GraphWriteRefused):
            await w.write(work)
    assert await w.readers(doc) == {"ann"}


async def test_nobody_of_another_organization_is_granted(w: World) -> None:
    box, doc, stranger = ids(w, "box", "doc", "stranger")
    w.people["stranger"] = (stranger, f"uid-{stranger}")
    await w.provider.batch_upsert_nodes(
        [{"_key": stranger, "id": stranger, "userId": f"uid-{stranger}", "orgId": uuid.uuid4().hex[:24],
          "email": "s@x.io", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.USERS.value)
    await w.container(box)
    await w.item(doc, box)

    for holder in (w.user("stranger"), gw.Holder(Grant("org"), uuid.uuid4().hex[:24], C.ORGS.value)):
        async def work(tx: Any, holder: gw.Holder = holder) -> None:  # noqa: ANN401
            await gw.change_access(tx, w.node("item", doc), add=[holder], remove=[])

        with pytest.raises(gw.GraphWriteRefused):
            await w.write(work)


async def test_a_refusal_rolls_back_what_was_written_before_it(w: World) -> None:
    box, doc = ids(w, "box", "doc")
    await w.container(box)

    async def work(tx: Any) -> None:  # noqa: ANN401
        await gw.put_item(tx, w.record(doc), container_id=box, parent_id=None)
        await gw.replace_access(tx, w.node("item", doc), AccessWrite("none", "any"), above_id=None,
                                holders=[gw.Holder(Grant("user", email="no@x.io"), f"nobody-{doc}", C.USERS.value)])

    with pytest.raises(gw.GraphWriteRefused):
        await w.write(work)
    assert await w.provider.get_nodes_by_field_in(C.RECORDS.value, "_key", [doc], None, raise_on_error=True) == []


async def test_children_elsewhere_stop_inheriting(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    one, two, up, low, far = ids(w, "one", "two", "up", "low", "far")
    await w.container(one, "ann")
    await w.container(two)
    await w.item(up, one, "bob")
    await w.item(low, one, parent=up, inherit="parent")
    await w.item(far, two, parent=up, inherit="parent")

    async def cut(tx: Any) -> list[str]:  # noqa: ANN401
        return await gw.cut_children(tx, w.node("item", up), one)

    monkeypatch.setattr(gw, "MAX_CUT_CHILDREN", 0)
    with pytest.raises(gw.GraphWriteRefused):
        await w.write(cut)
    assert await w.readers(far) == {"bob"}
    monkeypatch.undo()
    assert await w.write(cut) == [far]
    assert await w.readers(far) == set()
    assert await w.readers(low) == {"bob"}


async def test_removed_nodes_are_gone_and_removing_again_is_fine(w: World) -> None:
    box, doc = ids(w, "box", "doc")
    await w.container(box, "ann")
    await w.item(doc, box, inherit="container")

    async def remove(tx: Any) -> bool:  # noqa: ANN401
        return await gw.remove_nodes(tx, [w.node("item", doc), w.node("container", box)])

    assert await w.write(remove) is True
    assert await w.readers(doc) == set()
    assert await w.write(remove) is False


async def test_item_under_a_parent_leaves_the_containers_page_when_it_stops_inheriting(w: World) -> None:
    box, up, low = ids(w, "box", "up", "low")
    await w.container(box, "ann")
    await w.item(up, box, inherit="container")
    await w.item(low, box, "ann", parent=up, inherit="parent")
    assert await w.page(box) == [up]
    assert await w.readers(low) == {"ann"}

    async def inherit(source: str, above: str) -> None:
        async def work(tx: Any) -> None:  # noqa: ANN401
            await gw.replace_access(tx, w.node("item", low), AccessWrite(source, "any"), holders=None, above_id=above)
        await w.write(work)

    await inherit("container", box)
    assert await w.page(box) == [low, up]
    await inherit("parent", up)
    assert await w.page(box) == [up]
    assert await w.readers(low) == {"ann"}


async def test_an_item_whose_parent_is_gone_can_be_given_to_its_container(w: World) -> None:
    box, up, low = ids(w, "box", "up", "low")
    await w.container(box, "ann")
    await w.item(up, box, inherit="container")
    await w.item(low, box, parent=up, inherit="parent")

    async def move(tx: Any) -> None:  # noqa: ANN401
        await gw.remove_nodes(tx, [w.node("item", up)])
        await gw.replace_access(tx, w.node("item", low), AccessWrite("container", "any"), holders=None, above_id=box)

    await w.write(move)
    assert await w.readers(low) == {"ann"}
    assert await w.page(box) == [low]


async def test_another_organization_reads_and_changes_nothing(w: World) -> None:
    box, up, low = ids(w, "box", "up", "low")
    await w.container(box, "ann")
    await w.item(up, box, "bob")
    await w.item(low, box, parent=up, inherit="parent")
    other = gw.Node(uuid.uuid4().hex[:24], w.conn, "item", up)

    for work in (lambda tx: gw.cut_children(tx, other, None), lambda tx: gw.stored_grants(tx, other),
                 lambda tx: gw.remove_nodes(tx, [other])):
        with pytest.raises(gw.GraphWriteRefused):
            await w.write(work)
    assert await w.readers(low) == {"bob"}


@pytest.mark.parametrize("source", ["missing", "another organization's"])
async def test_nothing_is_filed_in_a_source_that_is_not_the_organizations(w: World, source: str) -> None:
    [conn] = ids(w, "nowhere")
    if source != "missing":
        await w.provider.batch_upsert_nodes(
            [{"_key": conn, "id": conn, "orgId": uuid.uuid4().hex[:24], "name": conn, "type": Connectors.WEB.value,
              "appGroup": "Web", "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
            C.APPS.value)
    box, doc, team = ids(w, "box", "doc", "team")

    async def put_box(tx: Any) -> None:  # noqa: ANN401
        group = w.group(box)
        group.connector_id = conn
        await gw.put_container(tx, group, parent_id=None)

    async def put_doc(tx: Any) -> None:  # noqa: ANN401
        await gw.put_item(tx, w.record(doc, conn=conn), container_id=None, parent_id=None)

    async def put_team(tx: Any) -> None:  # noqa: ANN401
        w.made[C.GROUPS.value].add(team)
        await gw.put_group_node(tx, AppUserGroup(
            id=team, org_id=w.org, name="team", app_name=Connectors.WEB, connector_id=conn, source_user_group_id="team"))

    try:
        for work in (put_box, put_doc, put_team):
            with pytest.raises(gw.GraphWriteRefused):
                await w.write(work)
    finally:
        await w.provider.delete_nodes_and_edges([conn], C.APPS.value)


@pytest.mark.parametrize("write", [AccessWrite("none", "most"), AccessWrite("both", "any")])
async def test_an_unknown_access_value_is_refused(w: World, write: AccessWrite) -> None:
    box, doc = ids(w, "box", "doc")
    await w.container(box)
    await w.item(doc, box, "ann", combine="all")

    async def work(tx: Any) -> None:  # noqa: ANN401
        await gw.replace_access(tx, w.node("item", doc), write, holders=None, above_id=box)

    with pytest.raises(gw.GraphWriteRefused):
        await w.write(work)
    assert await w.readers(doc) == set()


async def test_a_delete_stays_inside_its_transaction(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    box, doc = ids(w, "box", "doc")
    await w.container(box, "ann")
    await w.item(doc, box, inherit="container")
    outside: list[str] = []
    for name in ("delete_blocks_for_records", "delete_nodes_and_edges", "kh_scope_mark_changed"):
        real = getattr(w.provider, name)

        async def spy(*args: Any, _name: str = name, _real: Any = real, **kwargs: Any) -> Any:  # noqa: ANN401
            if kwargs.get("transaction") is None:
                outside.append(_name)
            return await _real(*args, **kwargs)

        monkeypatch.setattr(w.provider, name, spy)

    async def remove_then_fail(tx: Any) -> None:  # noqa: ANN401
        await gw.remove_nodes(tx, [w.node("item", doc)])
        raise gw.GraphWriteRefused("later")

    with pytest.raises(gw.GraphWriteRefused):
        await w.write(remove_then_fail)
    assert await w.readers(doc) == {"ann"}
    assert await w.provider.get_document(doc, C.FILES.value)

    async def remove(tx: Any) -> bool:  # noqa: ANN401
        return await gw.remove_nodes(tx, [w.node("item", doc)])

    assert await w.write(remove) is True
    assert not await w.provider.get_document(doc, C.FILES.value)
    assert outside == []


async def test_removals_cost_the_same_number_of_writes_however_many(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    box, doc, team = ids(w, "box", "doc", "team")
    await w.container(box)
    await w.item(doc, box, "ann", "bob", "cat")
    calls: list[str] = []
    for name in ("delete_edge", "batch_delete_edges"):
        real = getattr(w.provider, name)

        async def spy(*args: Any, _name: str = name, _real: Any = real, **kwargs: Any) -> Any:  # noqa: ANN401
            calls.append(_name)
            return await _real(*args, **kwargs)

        monkeypatch.setattr(w.provider, name, spy)

    async def take(tx: Any) -> bool:  # noqa: ANN401
        return (await gw.change_access(tx, w.node("item", doc), add=[], remove=[w.user(n).grant for n in w.people])).narrowed

    assert await w.write(take) is True
    assert calls == ["batch_delete_edges"]


async def test_a_revoke_is_applied_without_a_licence(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The licence stops the copying of a connector's access; what an owner pushes and takes back is not that."""
    from app.connectors.core.base.data_processor import (
        data_source_entities_processor as processor,
    )

    box, doc = ids(w, "box", "doc")
    await w.provider.batch_update_nodes([{"_key": w.conn, "id": w.conn, "type": "CONFLUENCE"}], C.APPS.value)
    await w.container(box)
    await w.item(doc, box, "ann")

    async def unlicensed(_: object) -> bool:
        return False

    monkeypatch.setattr(processor, "permission_sync_licensed", unlicensed)
    w.processor.config_service = MagicMock()
    w.processor._reads_licence = True
    assert await w.processor._unlicensed(w.conn) is True

    async def take(tx: Any) -> None:  # noqa: ANN401
        await gw.replace_access(tx, w.node("item", doc), AccessWrite("none", "any"), holders=[], above_id=None)

    await w.write(take)
    assert await w.readers(doc) == set()


def test_a_custom_source_is_open_to_the_licence_gate() -> None:
    assert Connectors.CUSTOM_SOURCE.value in OPEN_CONNECTOR_TYPES


async def test_a_custom_source_is_never_stamped_for_the_fast_listing(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    if not hasattr(w.provider, "client"):
        return  # Only Neo4j keeps these stamps; the other stores always list with the full query.
    monkeypatch.setenv("KH_SCOPE_MODE", "on")
    w.provider._kh_state_ready = True
    await w.provider.batch_update_nodes([{"_key": w.conn, "id": w.conn, "type": "Custom Source"}], C.APPS.value)
    ann, account = w.people["ann"]
    await w.provider.batch_update_nodes([{"_key": ann, "id": ann, "pushOpenFor": account}], C.USERS.value)
    box, doc = ids(w, "box", "doc")
    await w.container(box, "ann")
    await w.item(doc, box, inherit="container")

    async def listed() -> list[str]:
        key = w.people["ann"][0]
        access = await w.provider.get_knowledge_hub_access_v3(key, w.org)
        page = await w.provider.get_knowledge_hub_connector_page_v3(
            w.conn, w.org, access["grantee_ids"], access["gated_app_ids"], access.get("granted_ids"), user_key=key,
            start_id=w.conn, start_type="app", flatten=True, limit=50, include_scope=False)
        return sorted(r["id"] for r in page["rows"])

    assert (await w.provider.kh_scope_stamp(w.conn))["stamped"] is False
    assert w.conn not in [r.get("connector") for r in await w.provider.kh_scope_restamp_stale(w.org)]
    assert await listed() == [box, doc]

    async def close(tx: Any) -> None:  # noqa: ANN401
        await gw.replace_access(tx, w.node("item", doc), AccessWrite("none", "any"), holders=[], above_id=None)

    await w.write(close)
    assert await listed() == [box]


async def test_a_listing_total_counts_only_what_the_reader_may_open(w: World) -> None:
    """A number is a disclosure too: the total of a pushed source's listing, exact ones and filtered ones included, holds
    only what its reader may open. ``cat`` was given the container and has no open door, so nothing is counted for them."""
    await w.provider.batch_update_nodes([{"_key": w.conn, "id": w.conn, "type": Connectors.CUSTOM_SOURCE.value}], C.APPS.value)
    await w.provider.batch_update_nodes(
        [{"_key": k, "id": k, "pushOpenFor": u} for n, (k, u) in w.people.items() if n != "cat"], C.USERS.value)
    box, seen, hidden = ids(w, "box", "seen", "hidden")
    await w.container(box, "ann", "cat")
    await w.item(seen, box, inherit="container")
    await w.item(hidden, box, "bob")
    await w.listing_ready()

    # A provider that counts every row when asked is asked too.
    asks = [{}]
    if "exact_total" in inspect.signature(w.provider.get_knowledge_hub_connector_page_v3).parameters:
        asks.append({"exact_total": True})
    for name, may_open in (("ann", {box, seen}), ("bob", {hidden}), ("cat", set())):
        key = w.people[name][0]
        access = await w.provider.get_knowledge_hub_access_v3(key, w.org)
        for filters in (None, {"indexing_status": [status.value for status in ProgressStatus]}):
            for ask in asks:
                page = await w.provider.get_knowledge_hub_connector_page_v3(
                    w.conn, w.org, access["grantee_ids"], access["gated_app_ids"], user_key=key, start_id=w.conn,
                    start_type="app", flatten=True, limit=50, filters=filters, include_total=True, **ask)
                listed = {r["id"] for r in page["rows"]}
                wanted = may_open if filters is None else may_open - {box}
                assert listed == wanted, (name, filters, ask)
                assert page["total"] == len(wanted), (name, filters, ask, page)
