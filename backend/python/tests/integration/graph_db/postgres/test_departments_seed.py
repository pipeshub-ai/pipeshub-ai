"""Departments on PostgreSQL: a new org gets the default ones and its records link to them, and the start-up step gives an org made
before that its departments and links the records it classified meanwhile, from the names their classification kept.

``ensure_schema`` seeds the global departments on Neo4j and ArangoDB; on PostgreSQL every row is in an org's partition, so each org
holds its own copy, written under the org. Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from app.config.constants.arangodb import AccountType, CollectionNames, DepartmentNames
from app.core.org_context import OrgContext, bind
from app.migrations.departments_migration import run_departments_migration
from app.models.blocks import SemanticMetadata
from app.modules.transformers.graphdb import GraphDBTransformer
from app.services.graph_db.taxonomy import global_department_key
from app.services.messaging.kafka.handlers.entity import EntityEventService
from tests.integration.graph_db.postgres.pg_support import new_org
from tests.support.eventually import until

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

        assert await pg_provider.relink_classified_departments(org, batch_size=2) == {"linked": 5}
        assert await pg_provider.relink_classified_departments(org, batch_size=2) == {"linked": 0}
        assert len(await _record_links(pg_provider, org)) == 5


async def _relink_while_uncommitted(pg_provider: Any, org: str, write: str) -> tuple[dict, bool]:  # noqa: ANN401
    """The relink run while another connection holds ``write`` (one statement on the org) uncommitted, committed once the relink waits
    for it or has ended; the relink's answer, and whether it waited."""
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    watch = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        writer = admin.transaction()
        await writer.start()
        await admin.execute(write, org)

        async def relink() -> dict:
            with _in(org):
                return await pg_provider.relink_classified_departments(org)

        waits: list[int] = []

        async def watch_for_the_wait() -> None:
            while True:
                waits.append(await watch.fetchval("""SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'
                    AND query LIKE '%pipeshub:graph.relink_classified_departments%'"""))

        task = asyncio.create_task(relink())
        watcher = asyncio.create_task(watch_for_the_wait())
        try:
            await until(lambda: task.done() or any(waits))
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        waited = any(waits)
        await writer.commit()
        return await task, waited
    finally:
        await watch.close()
        await admin.close()


async def test_a_revision_written_while_the_relink_reads_its_page_is_not_linked_with_the_old_names(pg_provider, org: str) -> None:
    """A new revision of a record commits while the relink's page statement runs: the record is read in its new state, whose
    classification has not completed, so the superseded revision's department names are not linked to it."""
    from app.services.graph_db.departments import ensure_org_departments

    with _in(org):
        await pg_provider.batch_upsert_nodes([{"_key": org, "name": "Acme"}], _ORGS)
        await _classified(pg_provider, org, "r1", "1", ["Sales"])
        await ensure_org_departments(pg_provider, org)
    answer, waited = await _relink_while_uncommitted(
        pg_provider, org, """UPDATE graph.nodes SET doc = doc || '{"contentRev": "2"}'::jsonb WHERE org_id = $1 AND coll = 'records' AND id = 'r1'""")
    assert answer == {"linked": 0}, "the old revision's departments were linked"
    assert waited, "the relink did not wait for the revision being written"
    with _in(org):
        assert await _record_links(pg_provider, org) == []


async def test_a_classification_of_the_same_revision_started_meanwhile_is_not_linked_from_its_old_output(pg_provider, org: str) -> None:
    """The record's revision is classified again (a forced reindex) and its stage state is claimed while the relink's page runs: the
    state is read as claimed, not as the completed output the classification is replacing, so nothing is linked from that output."""
    from app.services.graph_db.departments import ensure_org_departments

    with _in(org):
        await pg_provider.batch_upsert_nodes([{"_key": org, "name": "Acme"}], _ORGS)
        await _classified(pg_provider, org, "r1", "1", ["Sales"])
        await ensure_org_departments(pg_provider, org)
    answer, waited = await _relink_while_uncommitted(
        pg_provider, org, """UPDATE graph.nodes SET doc = doc || '{"status": "IN_PROGRESS"}'::jsonb
            WHERE org_id = $1 AND coll = 'stageStates' AND id = 'v-r1:1:classify'""")
    assert answer == {"linked": 0}, "the output being replaced was linked"
    assert waited, "the relink did not wait for the stage state being claimed"
    with _in(org):
        assert await _record_links(pg_provider, org) == []


async def test_the_relink_refuses_another_org(pg_provider, org: str) -> None:
    from app.core.org_context import OrgMismatch

    with _in(org), pytest.raises(OrgMismatch):
        await pg_provider.relink_classified_departments(new_org())

