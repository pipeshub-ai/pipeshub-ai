"""Departments on PostgreSQL: a new org gets the default ones and its records link to them, and the start-up step gives an org made
before that its departments and links the records it classified meanwhile, from the names their classification kept.

``ensure_schema`` seeds the global departments on Neo4j and ArangoDB; on PostgreSQL every row is in an org's partition, so each org
holds its own copy, written under the org. Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

import app.core.db.uow as uow
from app.config.constants.arangodb import AccountType, CollectionNames, DepartmentNames
from app.core.org_context import OrgContext, bind
from app.migrations.departments_migration import run_departments_migration
from app.models.blocks import SemanticMetadata
from app.modules.transformers.graphdb import GraphDBTransformer
from app.services.graph_db.taxonomy import global_department_key
from app.services.messaging.kafka.handlers.entity import EntityEventService
from tests.integration.graph_db.postgres.pg_support import new_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

_LOG = logging.getLogger("pg-departments")
_NAMES = sorted(d.value for d in DepartmentNames)
_DEPTS, _ORGS, _RECORDS = CollectionNames.DEPARTMENTS.value, CollectionNames.ORGS.value, CollectionNames.RECORDS.value


class _OneOrg:
    """The provider, listing only this test's org: the start-up step must not write the other tests' orgs of the shared database."""

    def __init__(self, provider: Any, org: str) -> None:  # noqa: ANN401
        self._p, self._org = provider, org

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._p, name)

    async def get_all_orgs(self, active: bool = False, **_: Any) -> list[dict]:  # noqa: ANN401
        return [d for d in await self._p.get_all_orgs(active=active, raise_on_error=True) if d.get("_key", d.get("id")) == self._org]


@pytest.fixture
async def org(pg_provider, pg_db) -> AsyncIterator[str]:
    org = new_org()
    yield org
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


def _in(org: str) -> Any:  # noqa: ANN401
    return bind(OrgContext(org, None, "job", "job:test", "t"))


def _service(provider: Any) -> EntityEventService:  # noqa: ANN401
    svc = EntityEventService(logger=_LOG, graph_provider=provider, app_container=MagicMock())
    svc._create_all_team_for_org = AsyncMock()
    return svc


async def _rows(p: Any, sql: str, *args: Any) -> list:  # noqa: ANN401
    return sorted(tuple(r) for r in await p._q(lambda tx: tx.fetch(sql, *args), None))


async def _departments(p: Any, org: str) -> list[tuple]:  # noqa: ANN401
    return await _rows(p, "SELECT doc->>'departmentName', id, doc->>'orgId' FROM graph.nodes WHERE org_id = $1 AND coll = 'departments'", org)


async def _org_links(p: Any, org: str) -> list[tuple]:  # noqa: ANN401
    return await _rows(p, """SELECT to_id FROM graph.edges WHERE org_id = $1 AND coll = 'orgDepartmentRelation' AND from_coll = 'organizations'
        AND from_id = $1 AND to_coll = 'departments'""", org)


async def _record_links(p: Any, org: str) -> list[tuple]:  # noqa: ANN401
    return await _rows(p, """SELECT from_id, to_id FROM graph.edges WHERE org_id = $1 AND coll = 'belongsToDepartment'""", org)


def _seeded() -> list[tuple]:
    return sorted((name, global_department_key(name), None) for name in _NAMES)


def _keys() -> list[tuple]:
    return sorted((global_department_key(name),) for name in _NAMES)


async def _created(provider: Any, org: str, *, bootstrap: bool = False) -> None:  # noqa: ANN401
    with _in(org):
        await _service(provider)._handle_org_created({"orgId": org, "accountType": AccountType.ENTERPRISE.value, "userId": "u-1"}, bootstrap=bootstrap)


async def _migrate(provider: Any, org: str, config: MagicMock) -> dict:  # noqa: ANN401
    # an empty context, as start-up runs it: the step binds each org itself
    return await asyncio.create_task(run_departments_migration(_OneOrg(provider, org), config, _LOG), context=contextvars.Context())


def _config() -> MagicMock:
    stored: dict = {}
    config = MagicMock()
    config.get_config = AsyncMock(side_effect=lambda key, *a, **k: stored.get(key))
    config.set_config = AsyncMock(side_effect=lambda key, value, *a, **k: stored.__setitem__(key, value))
    return config


@pytest.mark.parametrize("bootstrap", [False, True], ids=["org-created-event", "bootstrap"])
async def test_a_new_org_gets_the_departments_and_a_classified_record_links_to_one(
    pg_provider, org: str, monkeypatch: pytest.MonkeyPatch, bootstrap: bool,
) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")      # as the application writes them
    await _created(pg_provider, org, bootstrap=bootstrap)

    with _in(org):
        assert await _departments(pg_provider, org) == _seeded()
        assert await _org_links(pg_provider, org) == _keys()
        assert sorted(await pg_provider.get_departments(org)) == _NAMES

        monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")     # a hand-built record
        await pg_provider.batch_upsert_nodes([{"_key": "r1", "orgId": org, "recordName": "r1"}], _RECORDS)
        await GraphDBTransformer(graph_provider=pg_provider, logger=_LOG).write_taxonomy(
            "r1", SemanticMetadata(departments=["Engineering/Technology"], categories=[], topics=[], languages=[]),
        )
        assert await _record_links(pg_provider, org) == [("r1", global_department_key("Engineering/Technology"))]


async def test_a_bootstrap_retried_after_the_org_was_written_still_seeds_and_links_the_departments(pg_provider, org: str) -> None:
    with _in(org):
        await pg_provider.batch_upsert_nodes([{"_key": org, "name": "Acme", "accountType": "enterprise", "isActive": True}], _ORGS)
    await _created(pg_provider, org, bootstrap=True)

    with _in(org):
        assert await _departments(pg_provider, org) == _seeded()
        assert await _org_links(pg_provider, org) == _keys()


async def _classified(p: Any, org: str, record: str, rev: str, departments: list[str] | str, *,  # noqa: ANN401
                      kept_rev: str | None = None, status: str = "COMPLETED") -> None:
    """A record at ``rev`` and the classify stage state of ``kept_rev`` (its own by default), whose output names ``departments``."""
    vrid = f"v-{record}"
    await p.batch_upsert_nodes([{"_key": record, "orgId": org, "recordName": record, "virtualRecordId": vrid, "contentRev": rev}], _RECORDS)
    output = departments if isinstance(departments, str) else SemanticMetadata(departments=departments).model_dump_json()
    await p.batch_upsert_nodes([{"_key": f"{vrid}:{kept_rev or rev}:classify", "orgId": org, "stage": "classify", "status": status,
                                 "virtualRecordId": vrid, "rev": kept_rev or rev, "recordIds": [record], "output": output}],
                               CollectionNames.STAGE_STATES.value)


async def test_the_start_up_step_gives_an_older_org_its_departments_and_links_what_it_classified_once(pg_provider, org: str) -> None:
    """An org made before departments were seeded, whose records were classified with none to link to."""
    with _in(org):
        await pg_provider.batch_upsert_nodes([{"_key": org, "name": "Acme", "entityIndexState": "v3:done"}], _ORGS)
        await _classified(pg_provider, org, "sales", "2", ["Sales", "Finance", "Not a department"])
        await _classified(pg_provider, org, "stale", "3", ["Legal"], kept_rev="2")           # its current revision was not classified yet
        await _classified(pg_provider, org, "running", "1", ["Legal"], status="IN_PROGRESS")
        await _classified(pg_provider, org, "unreadable", "1", "{not json")
        await _classified(pg_provider, org, "none", "1", [])
        await pg_provider.batch_upsert_nodes([{"_key": "plain", "orgId": org, "recordName": "plain"}], _RECORDS)
        # a record classified since the org got departments keeps what that classification wrote
        await pg_provider.batch_upsert_nodes([{"_key": "own", "departmentName": "Legal", "orgId": org}], _DEPTS)
        await _classified(pg_provider, org, "relinked", "1", ["Legal"])
        await _classified(pg_provider, org, "done", "1", ["Sales"])
        await pg_provider.batch_create_edges([{"from_collection": "records", "from_id": "done", "to_collection": "departments",
                                               "to_id": "own", "createdAtTimestamp": 1}], CollectionNames.BELONGS_TO_DEPARTMENT.value)
    config = _config()

    first = await _migrate(pg_provider, org, config)
    with _in(org):
        departments, links, org_links = await _departments(pg_provider, org), await _record_links(pg_provider, org), await _org_links(pg_provider, org)
        org_doc = await pg_provider.get_document(org, _ORGS)

    assert first == {"success": True, "created": len(_NAMES), "linked": 3}
    assert departments == sorted([*_seeded(), ("Legal", "own", org)])
    assert links == sorted([
        ("done", "own"),
        ("relinked", "own"),         # the org's own department of the name before the global one
        ("sales", global_department_key("Finance")),
        ("sales", global_department_key("Sales")),
    ])
    assert org_links == _keys()      # the global ones only, as on the other stores
    assert "entityIndexState" not in org_doc, "the entity-index pass runs again for the new departments and links"

    second = await _migrate(pg_provider, org, config)
    with _in(org):
        assert (await _departments(pg_provider, org), await _record_links(pg_provider, org), await _org_links(pg_provider, org)) == (
            departments, links, org_links)
    assert second == {"success": True, "created": 0, "linked": 0}


async def test_the_relink_pages_through_every_record_and_links_nothing_twice(pg_provider, org: str) -> None:
    """The flag only saves the scan: a relink that runs again (an unread flag) finds every classified record linked already."""
    from app.services.graph_db.departments import ensure_org_departments

    with _in(org):
        await pg_provider.batch_upsert_nodes([{"_key": org, "name": "Acme"}], _ORGS)
        for i in range(5):
            await _classified(pg_provider, org, f"r{i}", "1", ["Sales"])
        await ensure_org_departments(pg_provider, org)

        assert await pg_provider.relink_classified_departments(org, batch_size=2) == {"linked": 5, "pending": 0}
        assert await pg_provider.relink_classified_departments(org, batch_size=2) == {"linked": 0, "pending": 0}
        assert len(await _record_links(pg_provider, org)) == 5


async def _relink_overtaken_by(pg_provider: Any, org: str, *writes: str, fail_settle: bool = False, before_settle: tuple[str, ...] = ()) -> dict:  # noqa: ANN401
    """The relink, with ``writes`` (statements on the org) committed by another connection once its first page's statement has run and
    before that page commits: a writer that overtook the page's snapshot, as a revision and its classification committing while the page
    ran. ``before_settle`` are committed after the page and before its settle reads. ``fail_settle`` makes the statement that settles the page's edges fail (a timeout after the page committed)."""
    real = uow.Tx._run
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    done: list[bool] = []

    async def spy(self: Any, op: Any, sql: str, *args: Any, internal: bool = False) -> object:  # noqa: ANN401
        if "pipeshub:graph.relink_classified_departments_undo " in sql[:120]:
            for write in before_settle:
                await admin.execute(write, org)
            if fail_settle:
                raise asyncpg.exceptions.QueryCanceledError("statement timeout")
        answer = await real(self, op, sql, *args, internal=internal)
        if "pipeshub:graph.relink_classified_departments " in sql[:120] and not done:
            done.append(True)
            for write in writes:
                await admin.execute(write, org)
        return answer

    try:
        uow.Tx._run = spy
        with _in(org):
            answer = await pg_provider.relink_classified_departments(org)
    finally:
        uow.Tx._run = real
        await admin.close()
    assert done, "the relink ran no page"
    return answer


def _edge(record: str, department: str) -> str:
    """A classification's department edge on ``record``, as its reconcile writes it."""
    return (f"INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc) VALUES ($1, 'belongsToDepartment', "
            f"'records', '{record}', 'departments', '{global_department_key(department)}', '', '{{\"createdAtTimestamp\": 1}}'::jsonb) "
            f"ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc")


def _state(record: str, rev: str, departments: list[str]) -> str:
    """A completed classify state of ``record`` at ``rev`` (written or rewritten) whose output names ``departments``."""
    output = SemanticMetadata(departments=departments).model_dump_json().replace("'", "''")
    doc = (f"jsonb_build_object('orgId', $1::text, 'stage', 'classify', 'status', 'COMPLETED', 'virtualRecordId', 'v-{record}', 'rev', "
           f"'{rev}', 'recordIds', jsonb_build_array('{record}'), 'output', '{output}'::text)")
    return (f"INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'stageStates', 'v-{record}:{rev}:classify', {doc}) "
            f"ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = EXCLUDED.doc")


async def _one_classified_record(pg_provider: Any, org: str) -> None:  # noqa: ANN401
    from app.services.graph_db.departments import ensure_org_departments

    with _in(org):
        await pg_provider.batch_upsert_nodes([{"_key": org, "name": "Acme"}], _ORGS)
        await _classified(pg_provider, org, "r1", "1", ["Sales"])
        await ensure_org_departments(pg_provider, org)


async def test_a_new_revision_classified_while_the_page_ran_loses_the_old_revisions_departments(pg_provider, org: str) -> None:
    """Revision 2 and its classification commit after the page read revision 1 and before its edges were checked; the classification's
    reconcile read the edges before the page's committed, so it removed none. The undo deletes the page's edge its classification does
    not name, and leaves the classification's own."""
    await _one_classified_record(pg_provider, org)
    answer = await _relink_overtaken_by(
        pg_provider, org,
        """UPDATE graph.nodes SET doc = doc || '{"contentRev": "2"}'::jsonb WHERE org_id = $1 AND coll = 'records' AND id = 'r1'""",
        _state("r1", "2", ["Finance"]), _edge("r1", "Finance"))
    assert answer == {"linked": 0, "pending": 0}
    with _in(org):
        assert await _record_links(pg_provider, org) == [("r1", global_department_key("Finance"))]


async def test_the_same_revision_classified_again_while_the_page_ran_loses_the_departments_it_replaced(pg_provider, org: str) -> None:
    """A forced reindex classifies revision 1 again, with other departments, while the page runs: the page's edge from the replaced
    output is deleted."""
    await _one_classified_record(pg_provider, org)
    answer = await _relink_overtaken_by(pg_provider, org, _state("r1", "1", ["Finance"]), _edge("r1", "Finance"))
    assert answer == {"linked": 0, "pending": 0}
    with _in(org):
        assert await _record_links(pg_provider, org) == [("r1", global_department_key("Finance"))]


async def test_an_edge_the_new_classification_names_too_is_kept(pg_provider, org: str) -> None:
    """The undo deletes only what the record's current classification does not name: a page edge its reconcile kept stays."""
    await _one_classified_record(pg_provider, org)
    answer = await _relink_overtaken_by(
        pg_provider, org,
        """UPDATE graph.nodes SET doc = doc || '{"contentRev": "2"}'::jsonb WHERE org_id = $1 AND coll = 'records' AND id = 'r1'""",
        _state("r1", "2", ["Sales", "Finance"]), _edge("r1", "Finance"))
    assert answer == {"linked": 1, "pending": 0}
    with _in(org):
        assert await _record_links(pg_provider, org) == sorted([("r1", global_department_key("Finance")), ("r1", global_department_key("Sales"))])


_REV2 = """UPDATE graph.nodes SET doc = doc || '{"contentRev": "2"}'::jsonb WHERE org_id = $1 AND coll = 'records' AND id = 'r1'"""


def _running(record: str, rev: str) -> str:
    """The classify state of ``record`` at ``rev`` while a classification of it runs: it had been completed, and is IN_PROGRESS again."""
    return (f"UPDATE graph.nodes SET doc = doc || '{{\"status\": \"IN_PROGRESS\"}}'::jsonb WHERE org_id = $1 AND coll = 'stageStates' "
            f"AND id = 'v-{record}:{rev}:classify'")


def _completed(record: str, rev: str, departments: list[str]) -> str:
    output = SemanticMetadata(departments=departments).model_dump_json().replace("'", "''")
    return (f"UPDATE graph.nodes SET doc = doc || jsonb_build_object('status', 'COMPLETED', 'output', '{output}'::text) WHERE org_id = $1 "
            f"AND coll = 'stageStates' AND id = 'v-{record}:{rev}:classify'")


async def _marked(p: Any, org: str) -> list[tuple]:  # noqa: ANN401
    return await _rows(p, "SELECT from_id, to_id FROM graph.edges WHERE org_id = $1 AND coll = 'belongsToDepartment' AND doc ? 'relinkUnsettled'", org)


async def _again(p: Any, org: str) -> dict:  # noqa: ANN401
    with _in(org):
        return await p.relink_classified_departments(org)


async def test_an_edge_whose_record_is_being_classified_stays_marked_and_the_next_run_settles_it(pg_provider, org: str) -> None:
    """A running classification may have read the page's edge and kept it without writing it (it names the department), or have read
    before it committed. Deleting the edge on the strength of the running state lost the first case for good; the edge now waits, counted
    in ``pending``, and the next run decides from the completed output: kept when it names the department."""
    await _one_classified_record(pg_provider, org)
    answer = await _relink_overtaken_by(pg_provider, org, _running("r1", "1"))
    sales = global_department_key("Sales")
    assert answer == {"linked": 1, "pending": 1}
    with _in(org):
        assert await _record_links(pg_provider, org) == await _marked(pg_provider, org) == [("r1", sales)]

    assert await _again(pg_provider, org) == {"linked": 0, "pending": 1}      # still running: still undecided
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await admin.execute(_completed("r1", "1", ["Sales"]), org)       # the classification ended, naming the department
    finally:
        await admin.close()
    assert await _again(pg_provider, org) == {"linked": 0, "pending": 0}
    with _in(org):
        assert await _record_links(pg_provider, org) == [("r1", sales)]
        assert await _marked(pg_provider, org) == []


async def test_an_edge_the_ended_classification_does_not_name_is_deleted_by_the_next_run(pg_provider, org: str) -> None:
    """The classification read the record's edges before the page committed, so its reconcile removed nothing: once it ended without the
    department, the next run deletes the page's edge, though the record has a department edge by then."""
    await _one_classified_record(pg_provider, org)
    assert await _relink_overtaken_by(pg_provider, org, _running("r1", "1")) == {"linked": 1, "pending": 1}
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await admin.execute(_completed("r1", "1", ["Finance"]), org)
    finally:
        await admin.close()
    assert await _again(pg_provider, org) == {"linked": 0, "pending": 0}
    with _in(org):
        assert await _record_links(pg_provider, org) == []


async def test_a_settle_that_failed_after_the_page_committed_is_logged_and_made_by_the_next_run(
    pg_provider, org: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """The settle times out after the page's edge committed. The record has a department edge now, so the page skips it on the next run;
    the marker kept with the edge is what finds it, and the classification that replaced the revision then removes it."""
    await _one_classified_record(pg_provider, org)
    with caplog.at_level(logging.WARNING):
        answer = await _relink_overtaken_by(pg_provider, org, _REV2, _state("r1", "2", ["Finance"]), _edge("r1", "Finance"), fail_settle=True)
    assert answer == {"linked": 1, "pending": 1}      # the run goes on, and is not complete
    (line,) = [r for r in caplog.records if getattr(r, "step", None) == "undo"]
    assert line.levelno == logging.WARNING and line.page_after == "" and line.page_last == "r1"
    with _in(org):
        assert await _marked(pg_provider, org) == [("r1", global_department_key("Sales"))]

    assert await _again(pg_provider, org) == {"linked": 0, "pending": 0}
    with _in(org):
        assert await _record_links(pg_provider, org) == [("r1", global_department_key("Finance"))]


async def test_an_edge_a_classification_wrote_over_the_pages_is_never_deleted(pg_provider, org: str) -> None:
    """A classifier that re-runs a revision read the record's edges before the page committed, found no Sales edge and wrote one, which
    replaced the page's row. Its state is still IN_PROGRESS (or completed without the name) when the settle reads it; the edge is the
    classifier's, not the page's, and stays."""
    await _one_classified_record(pg_provider, org)
    answer = await _relink_overtaken_by(pg_provider, org, _state("r1", "1", ["Finance"]), before_settle=(_edge("r1", "Sales"),))
    assert answer == {"linked": 1, "pending": 0}      # the page wrote it; the classifier's write replaced it
    with _in(org):
        assert await _record_links(pg_provider, org) == [("r1", global_department_key("Sales"))]
        assert await _marked(pg_provider, org) == []


async def test_a_department_edge_another_writer_wrote_in_the_same_millisecond_is_not_the_pages(pg_provider, org: str, monkeypatch) -> None:
    """The page's edges are told apart by their marker, not by the timestamp they share with a writer that stamped the same millisecond."""
    from app.services.graph_db.postgres import taxonomy

    monkeypatch.setattr(taxonomy, "get_epoch_timestamp_in_ms", lambda: 1)
    await _one_classified_record(pg_provider, org)
    # a classification of the next revision is running, and wrote its Finance edge with the page's stamp
    answer = await _relink_overtaken_by(pg_provider, org, _REV2, _state("r1", "2", ["Sales"]), _running("r1", "2"), _edge("r1", "Finance"))
    with _in(org):
        links = await _record_links(pg_provider, org)
    assert (answer["pending"], links) == (1, sorted([("r1", global_department_key("Finance")), ("r1", global_department_key("Sales"))]))


async def test_the_relink_and_the_indexing_writers_never_deadlock(pg_provider, org: str) -> None:
    """Writers shaped as the indexing ones run against the relink of a few thousand classified records: a classification's edge write
    followed by its record update in one unit, and unordered multi-record updates that also write new revisions (the clears of
    ``batch_upsert_nodes``). They cannot deadlock with each other (one multi-record writer), and the relink takes no record lock, so
    none of them, and not the relink, ends in a deadlock."""
    import random

    from app.services.graph_db.departments import ensure_org_departments

    records = 3000
    with _in(org):
        await pg_provider.batch_upsert_nodes([{"_key": org, "name": "Acme"}], _ORGS)
        await pg_provider._q(lambda tx: tx.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, 'records', 'r' || lpad(i::text, 5, '0'), jsonb_build_object('orgId', $1::text, 'virtualRecordId', 'v' || i, 'contentRev', '1')
            FROM generate_series(1, $2::int) i""", org, records), None, write=True)
        await pg_provider._q(lambda tx: tx.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, 'stageStates', 'v' || i || ':1:classify', jsonb_build_object('orgId', $1::text, 'stage', 'classify', 'status', 'COMPLETED',
                   'virtualRecordId', 'v' || i, 'rev', '1', 'output', '{"departments": ["Sales", "Finance"]}')
            FROM generate_series(1, $2::int) i""", org, records), None, write=True)
        await ensure_org_departments(pg_provider, org)
    finance = global_department_key("Finance")
    ids = [f"r{i:05d}" for i in range(1, records + 1)]
    deadlocks: list[str] = []
    written: dict[str, int] = {"classify": 0, "clears": 0}      # the units each kind committed
    stop = asyncio.Event()
    ready = [asyncio.Event() for _ in range(4)]       # a writer sets its own once connected, so the relink starts against running writers

    async def writer(kind: str, seed: int) -> None:
        rnd = random.Random(seed)
        con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        ready[seed].set()
        try:
            while not stop.is_set():
                try:
                    async with con.transaction():
                        if kind == "classify":      # GraphDBTransformer.apply: the record's department edges, then its status
                            rid = rnd.choice(ids)
                            await con.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                                VALUES ($1, 'belongsToDepartment', 'records', $2, 'departments', $3, '', '{"createdAtTimestamp": 1}')
                                ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc""", org, rid, finance)
                            await con.execute("""UPDATE graph.nodes SET doc = doc || '{"extractionStatus": "COMPLETED"}'
                                WHERE org_id = $1 AND coll = 'records' AND id = $2""", org, rid)
                        else:                       # batch_upsert_nodes' clears, unordered, here writing new revisions too
                            await con.execute("""UPDATE graph.nodes n SET doc = n.doc - 'x' || jsonb_build_object('contentRev', (random() * 3)::int::text)
                                FROM unnest($2::text[]) AS u(id) WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = u.id""", org, rnd.sample(ids, 20))
                    written[kind] += 1
                except asyncpg.exceptions.DeadlockDetectedError:
                    deadlocks.append(kind)
        finally:
            await con.close()

    writers = [asyncio.create_task(writer(kind, n)) for n, kind in enumerate(["classify"] * 3 + ["clears"])]
    try:
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in ready)), timeout=30)
        with _in(org):
            for _ in range(3):      # the whole relink, three times over, while the writers run
                await pg_provider.relink_classified_departments(org, batch_size=500)
    finally:
        stop.set()
        await asyncio.gather(*writers)
    assert deadlocks == []
    # the writers wrote while the relink ran, each kind: a run whose writers wrote nothing would show no deadlock either
    assert written["classify"] > 0
    assert written["clears"] > 0


async def test_the_relink_refuses_another_org(pg_provider, org: str) -> None:
    from app.core.org_context import OrgMismatch

    with _in(org), pytest.raises(OrgMismatch):
        await pg_provider.relink_classified_departments(new_org())

