"""On Neo4j, ArangoDB and PostgreSQL: ``backfill_chat_authors`` gives the chat records a Slack connector stored before it linked
every writer as author the same author edges the connector's writer now writes, page by page, and stamps the connector.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (a backend the job names that is
unreachable fails the test).
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor import chat_author_backfill as runner
from app.connectors.core.base.data_processor.chat_authors import (
    CHAT_AUTHORS_COPIED_VERSION,
    CHAT_AUTHORS_VERSION,
)
from app.connectors.core.base.data_processor.record_people import link_record_people
from app.models.entities import FileRecord, MessageRecord, RecordType, SourcePerson
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.pushdown import Pushdown
from tests.integration.graph_db.postgres.pg_support import OrgBound
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("chat-authors-it")
C = CollectionNames
SLACK = Connectors.SLACK_WORKSPACE
CREATED = 1_765_000_000_000


@dataclass
class World:
    graph: IGraphDBProvider
    org: str
    run: str
    store: str
    app: str = ""
    made: dict[str, set[str]] = field(default_factory=dict)

    def id(self, name: str) -> str:
        return f"{self.run}-{name}"

    async def write(self, collection: str, docs: list[dict[str, Any]]) -> None:
        await self.graph.batch_upsert_nodes(docs, collection=collection)
        self.made.setdefault(collection, set()).update(d["id"] for d in docs)

    def message(self, name: str, *, authors: list[SourcePerson] | None = None) -> MessageRecord:
        return MessageRecord(id=self.id(name), org_id=self.org, record_name=name, record_type=RecordType.MESSAGE,
                             external_record_id=f"ext-{name}", version=1, origin=OriginTypes.CONNECTOR, connector_name=SLACK,
                             connector_id=self.app, indexing_status=ProgressStatus.COMPLETED.value, source_created_at=CREATED,
                             authors=authors)

    async def old_message(self, name: str, *writers: str) -> str:
        """A chat record as an earlier build stored it: its writers only as INVOLVED_IN (member -> record)."""
        record = self.message(name)
        await self.graph.batch_upsert_records([record])
        self.made.setdefault(C.RECORDS.value, set()).add(record.id)
        if writers:
            await self.graph.batch_create_entity_relations([
                {"_from": f"{C.USERS.value}/{self.id(w)}", "_to": f"{C.RECORDS.value}/{record.id}", "edgeType": "INVOLVED_IN",
                 "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "sourceTimestamp": CREATED} for w in writers])
        return record.id

    async def authors(self, record_id: str) -> set[tuple[Any, ...]]:
        """The record's author edges: (member, origin, source, source time)."""
        edges = await self.graph.get_edges_from_node(f"{C.RECORDS.value}/{record_id}", C.ENTITY_RELATIONS.value, raise_on_error=True)
        out = set()
        for e in edges:
            if e.get("edgeType") != "AUTHORED_BY":
                continue
            to = str(e.get("_to") or e.get("to_id") or "")
            out.add((to.rsplit("/", 1)[-1], e.get("origin"), e.get("source"), e.get("sourceTimestamp")))
        return out

    async def backfill(self, *, limit: int = 500, provider: Any = None) -> int:  # noqa: ANN401
        pages = 0
        while True:
            done = await (provider or self.graph).backfill_chat_authors(self.org, self.app, limit=limit)
            assert done is not None, "the connector is held by another process"
            pages += 1
            if done:
                return pages

    async def unstamp(self) -> None:
        await self.graph.batch_upsert_nodes([{**self._app_doc(), "chatAuthorsVersion": None, "chatAuthorsCursor": None,
                                              "chatAuthorsClaim": None, "chatAuthorsClaimUntil": None}], collection=C.APPS.value)

    def _app_doc(self) -> dict[str, Any]:
        return {"id": self.app, "orgId": self.org, "name": "Slack", "type": SLACK.value, "appGroup": "Slack", "scope": "team",
                "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}

    def another_process(self) -> Any:  # noqa: ANN401
        other = copy.copy(self.graph._p if self.store == "postgres" else self.graph)
        other._role_carrier_owner = f"other-{uuid.uuid4().hex[:8]}"  # type: ignore[attr-defined]
        return OrgBound(other, self.org) if self.store == "postgres" else other


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as cleanup:
        run = f"ca-{uuid.uuid4().hex[:10]}"
        org = f"org-{run}"
        if request.param == "postgres":
            graph, _db, org = await cleanup.enter_async_context(connect_postgres(logger))
        else:
            try:
                graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "chat_authors_it"))
            except Exception as exc:  # reported as a skip or a failure by backend_unavailable
                backend_unavailable(request.param, exc)
            if (disconnect := getattr(graph, "disconnect", None)) is not None:
                cleanup.push_async_callback(disconnect)
        w = World(graph, org, run, request.param)

        async def remove() -> None:
            for collection, ids in w.made.items():
                await graph.delete_nodes_and_edges(sorted(ids), collection)
        cleanup.push_async_callback(remove)
        w.app = w.id("slack")
        await w.write(C.APPS.value, [w._app_doc()])
        members = [w.id(n) for n in ("ann", "ben")]
        await w.write(C.USERS.value, [{"id": p, "userId": p, "orgId": org, "email": f"{p}@example.test", "fullName": p, "isActive": True}
                                      for p in members])
        yield w


async def test_older_chat_records_get_their_members_as_authors_and_the_connector_is_stamped(world: World) -> None:
    w = world
    both = await w.old_message("both", "ann", "ben")
    stranger = await w.old_message("stranger-only")      # its only writer had no member node: no INVOLVED_IN to copy
    file = FileRecord(id=w.id("file"), org_id=w.org, record_name="f", record_type=RecordType.FILE, external_record_id="ext-file", version=1,
                      origin=OriginTypes.CONNECTOR, connector_name=SLACK, connector_id=w.app, is_file=True,
                      indexing_status=ProgressStatus.COMPLETED.value)
    await w.graph.batch_upsert_records([file])
    w.made[C.RECORDS.value].add(file.id)
    assert await w.graph.get_chat_author_stamps(w.org, [w.app]) == {w.app: None}

    # One record a page: the stamp comes with the last page, never before it.
    pages = 0
    while not await w.graph.backfill_chat_authors(w.org, w.app, limit=1):
        pages += 1
        assert (await w.graph.get_chat_author_stamps(w.org, [w.app]))[w.app] is None
    assert pages >= 3
    assert await w.graph.get_chat_author_stamps(w.org, [w.app]) == {w.app: CHAT_AUTHORS_COPIED_VERSION}

    expected = {(w.id(m), "INFERRED", w.app, CREATED) for m in ("ann", "ben")}
    assert await w.authors(both) == expected
    assert await w.authors(stranger) == set()
    assert await w.authors(file.id) == set()
    carriers = (await w.graph.get_role_carriers(w.org, [w.app]))
    assert carriers.get(w.app) is None or "MESSAGE:AUTHORED_BY" in carriers[w.app]
    # Stamped: nothing more to do.
    assert await w.graph.backfill_chat_authors(w.org, w.app) is True


async def test_a_record_that_has_an_author_edge_is_left_alone_and_a_rerun_adds_nothing(world: World) -> None:
    w = world
    saved = w.message("saved", authors=[SourcePerson(source_id="U-ann", email=f"{w.id('ann')}@example.test")])
    await w.graph.batch_upsert_records([saved])
    w.made.setdefault(C.RECORDS.value, set()).add(saved.id)
    await w.graph.batch_create_entity_relations([
        {"_from": f"{C.USERS.value}/{w.id(m)}", "_to": f"{C.RECORDS.value}/{saved.id}", "edgeType": "INVOLVED_IN",
         "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for m in ("ann", "ben")])
    await link_record_people(saved, w.graph, logger)
    written = await w.authors(saved.id)
    assert {a[0] for a in written} == {w.id("ann")}
    old = await w.old_message("old", "ben")

    await w.backfill()
    assert await w.authors(saved.id) == written, "the connector writer's edges are the truth"
    after = {rid: await w.authors(rid) for rid in (saved.id, old)}
    await w.unstamp()
    await w.backfill()
    assert {rid: await w.authors(rid) for rid in (saved.id, old)} == after


async def test_the_copy_of_an_older_record_equals_what_the_connector_writes_now(world: World) -> None:
    w = world
    people = [SourcePerson(source_id=f"U-{m}", email=f"{w.id(m)}@example.test") for m in ("ann", "ben")]
    fresh = w.message("fresh", authors=people)
    await w.graph.batch_upsert_records([fresh])
    w.made.setdefault(C.RECORDS.value, set()).add(fresh.id)
    await link_record_people(fresh, w.graph, logger)
    assert await w.authors(fresh.id) == {(w.id(m), "INFERRED", w.app, CREATED) for m in ("ann", "ben")}
    old = await w.old_message("old-copy", "ann", "ben")
    await w.backfill()
    assert await w.authors(old) == await w.authors(fresh.id)


async def test_one_process_pages_a_connector_and_the_other_leaves_it_alone(world: World) -> None:
    w = world
    await w.old_message("a", "ann")
    await w.old_message("b", "ben")
    theirs = w.another_process()
    assert await w.graph.backfill_chat_authors(w.org, w.app, limit=1) is False
    assert await theirs.backfill_chat_authors(w.org, w.app, limit=1) is None, "a second process paged a held connector"
    assert (await w.graph.get_chat_author_stamps(w.org, [w.app]))[w.app] is None
    await w.backfill(limit=1)
    assert await theirs.backfill_chat_authors(w.org, w.app) is True


async def test_a_service_account_involved_in_an_older_record_is_never_copied_as_its_author(world: World) -> None:
    """The connector's writer links only people as authors; a machine identity on an old record stays involved only. Both
    ways a node says it is one: ``kind`` and, on a node written before ``kind``, the reserved address."""
    w = world
    await w.write(C.USERS.value, [
        {"id": w.id("svc"), "userId": w.id("svc"), "orgId": w.org, "email": f"{w.id('svc')}@example.test", "fullName": "svc",
         "isActive": True, "kind": "service"},
        {"id": w.id("old-svc"), "userId": w.id("old-svc"), "orgId": w.org, "email": f"{w.id('old-svc')}@service.pipeshub.internal",
         "fullName": "old-svc", "isActive": True},
    ])
    mixed = await w.old_message("mixed", "ann", "svc", "old-svc")
    machines = await w.old_message("machines-only", "svc", "old-svc")
    await w.backfill()
    assert await w.authors(mixed) == {(w.id("ann"), "INFERRED", w.app, CREATED)}
    assert await w.authors(machines) == set()


async def _mark(w: World, record_id: str) -> object:
    (row,) = await w.graph.get_record_query_rows(w.org, admitted=AdmittedIds.for_system_job(w.org, [record_id]), pushdown=Pushdown())
    return row.get("authorsPartial")


async def _saved(w: World, name: str, authors: list[SourcePerson] | None) -> str:
    record = w.message(name, authors=authors)
    await w.graph.batch_upsert_records([record])
    w.made.setdefault(C.RECORDS.value, set()).add(record.id)
    await link_record_people(record, w.graph, logger)
    return record.id


async def test_the_writer_marks_each_chat_record_and_the_row_carries_it(world: World) -> None:
    w = world
    linked = await _saved(w, "linked", [SourcePerson(source_id="U-ann", email=f"{w.id('ann')}@example.test")])
    apps = await _saved(w, "apps", [SourcePerson(source_id="B1", is_service_account=True)])
    nameless = await _saved(w, "nameless", [SourcePerson(source_id="U-ann", email=f"{w.id('ann')}@example.test"), SourcePerson()])
    unread = await _saved(w, "unread", None)
    old = await w.old_message("old", "ann")
    assert [await _mark(w, r) for r in (linked, apps, nameless, unread, old)] == [False, False, True, None, None]
    # An update that did not read the authors leaves the mark alone.
    await link_record_people(w.message("nameless", authors=None).model_copy(update={"id": nameless}), w.graph, logger)
    assert await _mark(w, nameless) is True


async def test_the_probe_scan_keeps_only_the_marked_chat_records(world: World) -> None:
    w = world
    await _saved(w, "whole", [SourcePerson(source_id="U-ann", email=f"{w.id('ann')}@example.test")])
    marked = await _saved(w, "partial", [SourcePerson()])
    old = await w.old_message("old", "ann")
    found = await w.graph.get_record_query_candidates(w.org, connector_ids=[w.app],
                                                      pushdown=Pushdown(partial_mark="authorsPartial", record_types=["MESSAGE"]))
    # A mark that is not false: true, or absent (stored before the mark), never a record settled whole.
    assert sorted(k.id for k in found.keys) == sorted([marked, old])


async def test_the_connector_is_stamped_for_the_record_query_only_when_every_chat_record_is_marked(world: World) -> None:
    w = world
    await _saved(w, "fresh", [SourcePerson(source_id="U-ann", email=f"{w.id('ann')}@example.test")])
    old = await w.old_message("old", "ann")
    assert await w.graph.chat_records_unmarked(w.org, w.app) is True
    await runner._run(w.graph, w.org, w.app, logger)
    assert await w.graph.get_chat_author_stamps(w.org, [w.app]) == {w.app: CHAT_AUTHORS_COPIED_VERSION}
    # A sync rewrites the old record with its authors: nothing is left unmarked, and the next start stamps it.
    await link_record_people(w.message("old", authors=[SourcePerson(source_id="U-ann", email=f"{w.id('ann')}@example.test")])
                             .model_copy(update={"id": old}), w.graph, logger)
    assert await w.graph.chat_records_unmarked(w.org, w.app) is False
    await runner._run(w.graph, w.org, w.app, logger)
    assert await w.graph.get_chat_author_stamps(w.org, [w.app]) == {w.app: CHAT_AUTHORS_VERSION}


async def test_a_chat_record_unmarked_after_the_stamp_is_still_found_by_the_probe(world: World) -> None:
    """A record written without the mark after the stamp (an older pod during a rolling deploy) is not read as whole: the
    probe takes a mark that is not false, absent included, so a named author over it keeps the line."""
    w = world
    await _saved(w, "whole", [SourcePerson(source_id="U-ann", email=f"{w.id('ann')}@example.test")])
    await runner._run(w.graph, w.org, w.app, logger)
    await runner._run(w.graph, w.org, w.app, logger)
    assert await w.graph.get_chat_author_stamps(w.org, [w.app]) == {w.app: CHAT_AUTHORS_VERSION}
    late = await w.old_message("late", "ann")
    found = await w.graph.get_record_query_candidates(w.org, connector_ids=[w.app],
                                                      pushdown=Pushdown(partial_mark="authorsPartial", record_types=["MESSAGE"]))
    assert [k.id for k in found.keys] == [late]


async def test_a_connector_settled_before_a_late_claim_is_not_paged_again(world: World) -> None:
    """A process that read the stamp before another settled it claims a connector already at ``CHAT_AUTHORS_VERSION``: it
    pages nothing and the settled stamp stays."""
    w = world
    old = await w.old_message("old", "ann")
    await w.graph.batch_upsert_nodes([{**w._app_doc(), "chatAuthorsVersion": CHAT_AUTHORS_VERSION}], collection=C.APPS.value)
    assert await w.graph.backfill_chat_authors(w.org, w.app) is True
    assert await w.authors(old) == set()
    assert await w.graph.get_chat_author_stamps(w.org, [w.app]) == {w.app: CHAT_AUTHORS_VERSION}


async def test_a_chat_record_the_writer_settled_gets_no_author_copied(world: World) -> None:
    """An app's burst the writer settled (``authorsPartial`` false, no author edge) whose poster the source still lists as
    involved keeps no author: the copy pass only fills records no write has settled."""
    w = world
    apps = await _saved(w, "apps", [SourcePerson(source_id="B1", is_service_account=True)])
    await w.graph.batch_create_entity_relations([
        {"_from": f"{C.USERS.value}/{w.id('ann')}", "_to": f"{C.RECORDS.value}/{apps}", "edgeType": "INVOLVED_IN",
         "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "sourceTimestamp": CREATED}])
    old = await w.old_message("old", "ben")
    await w.backfill()
    assert await w.authors(apps) == set()
    assert await _mark(w, apps) is False
    assert {a[0] for a in await w.authors(old)} == {w.id("ben")}


async def test_a_replace_says_which_person_it_saved_the_record_without(world: World) -> None:
    """A person removed after the writer looked it up: the record is saved without that link, and the replace returns it, so
    the writer's mark is settled from the edges written."""
    w = world
    rid = await w.old_message("r")
    gone_to = f"{C.PEOPLE.value}/{w.id('gone')}"
    edges = [{"_from": f"{C.RECORDS.value}/{rid}", "_to": to, "edgeType": "AUTHORED_BY", "origin": "INFERRED", "source": w.app,
              "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for to in (f"{C.USERS.value}/{w.id('ann')}", gone_to)]
    for attempt in range(2):
        try:
            gone = await w.graph.replace_record_entity_relations(rid, [C.USERS.value, C.PEOPLE.value], "INFERRED", edges)
            break
        except Exception as exc:  # a store that runs its caller again from the look-up first: once per record and person
            if attempt or type(exc).__name__ not in ("SerializationConflict", "LinkedPersonGone"):
                raise
    assert set(gone) == {gone_to}
    assert {a[0] for a in await w.authors(rid)} == {w.id("ann")}


@pytest.mark.parametrize("world", ["postgres"], indirect=True)    # a PostgreSQL plan; chosen at collection, as CI fails a skip
async def test_each_page_of_chat_records_is_read_by_primary_key_on_postgresql(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The page reads of chat records by id take the primary key, never a partial index of the records led by the org alone
    (``nodes_record_*``), which on the statistics of a first sync reads every record of the org for each page."""
    w = world
    from app.core.db import uow
    from app.services.graph_db.postgres import record_query as pg

    await w.old_message("old", "ann")
    sent: dict[str, tuple[str, tuple[Any, ...]]] = {}
    real = uow.Tx.fetch

    async def fetch(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if (tag := re.search(r"pipeshub:(graph\.(?:unmarked|lock)_chat_records)", sql)) is not None:
            sent[tag.group(1)] = (sql, args)
        return await real(self, sql, *args)
    monkeypatch.setattr(uow.Tx, "fetch", fetch)
    assert await w.graph.chat_records_unmarked(w.org, w.app) is True
    await w.backfill()
    monkeypatch.setattr(uow.Tx, "fetch", real)
    assert set(sent) == {"graph.unmarked_chat_records", "graph.lock_chat_records"}, set(sent)
    for tag, (sql, args) in sent.items():
        (raw,) = await w.graph._q(lambda tx, sql=sql, args=args: tx.fetch("EXPLAIN (FORMAT JSON) " + sql, *args), None, custom_plan=True, settings=pg._BY_KEY)
        # graph.nodes is partitioned: a read names its partition (nodes_h07) and the partition's copy of an index, so the primary key is its _pkey.
        reads = [n for n in _plan_nodes(json.loads(raw[0])[0]["Plan"]) if n.get("Relation Name", "").startswith("nodes")]
        assert reads, (tag, raw[0])
        for read in reads:
            assert read["Node Type"].startswith("Index"), (tag, read)
            assert read.get("Index Name", "").endswith("_pkey"), (tag, read)
            assert re.search(r"\bid = ANY", read.get("Index Cond", "")), (tag, read)


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", ()):
        yield from _plan_nodes(child)
