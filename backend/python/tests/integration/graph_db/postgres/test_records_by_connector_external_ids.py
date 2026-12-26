"""``get_records_by_connector_external_ids`` on PostgreSQL answers what ``get_record_by_external_id`` answers id by id: work periods read a
container's stored periods with it. It is one vetted read of graph_0044 (row-level security keeps a plain statement off the expression index).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.core.db.uow import Tx
from app.models.entities import Record, RecordType
from app.services.graph_db.common.record_visibility import RecordVisibility

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration


def _record(org: str, key: str, external_id: str, connector_id: str, *, deleted: bool = False) -> dict[str, Any]:
    doc = Record(
        id=key, org_id=org, record_name=external_id, record_type=RecordType.ITERATION,
        external_record_id=external_id, external_revision_id=f"rev-{external_id}", version=3,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=connector_id,
        external_record_group_id="10000",
    ).to_arango_base_record()
    doc["isDeleted"] = deleted
    return doc


async def test_one_call_answers_what_the_single_reads_answer_in_its_own_org(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    a = OrgBound(StandInProvider(logging.getLogger("by-external-ids"), pg_db), new_org())
    b = OrgBound(StandInProvider(logging.getLogger("by-external-ids"), pg_db), new_org())
    await a.batch_upsert_nodes([
        _record(a.org, "r1", "jira-sprint-10000-1", "jira-1"),
        _record(a.org, "r2", "jira-sprint-10000-2", "jira-1"),
        _record(a.org, "r3", "jira-sprint-10000-3", "jira-1", deleted=True),
        # Another connector's record with the same external id is not this connector's.
        _record(a.org, "r4", "jira-sprint-10000-1", "jira-2"),
    ], CollectionNames.RECORDS.value)
    # The same connector and external id in another org is not this org's.
    await b.batch_upsert_nodes([_record(b.org, "b5", "jira-sprint-10000-5", "jira-1")], CollectionNames.RECORDS.value)
    asked = ["jira-sprint-10000-1", "jira-sprint-10000-2", "jira-sprint-10000-3", "jira-sprint-10000-5", "jira-sprint-10000-404"]

    for visibility in (RecordVisibility.LIVE, RecordVisibility.ALL):
        batch = await a.get_records_by_connector_external_ids("jira-1", asked, visibility=visibility)
        single = {ext: r for ext in asked if (r := await a.get_record_by_external_id("jira-1", ext, visibility=visibility)) is not None}
        assert {k: v.id for k, v in batch.items()} == {k: v.id for k, v in single.items()}, visibility
        assert {k: (v.external_revision_id, v.version, v.external_record_group_id) for k, v in batch.items()} == \
            {k: (v.external_revision_id, v.version, v.external_record_group_id) for k, v in single.items()}, visibility
    assert {k: v.id for k, v in (await a.get_records_by_connector_external_ids("jira-1", asked)).items()} == \
        {"jira-sprint-10000-1": "r1", "jira-sprint-10000-2": "r2"}
    assert {k: v.id for k, v in (await a.get_records_by_connector_external_ids("jira-1", asked, visibility=RecordVisibility.ALL)).items()} == \
        {"jira-sprint-10000-1": "r1", "jira-sprint-10000-2": "r2", "jira-sprint-10000-3": "r3"}
    assert await a.get_records_by_connector_external_ids("jira-1", []) == {}

    sent: list[str] = []
    for name in ("fetch", "fetchrow"):
        real = getattr(Tx, name)

        async def spy(self: Tx, sql: str, *args: object, _real: Any = real) -> object:  # noqa: ANN401
            sent.append(sql)
            return await _real(self, sql, *args)
        monkeypatch.setattr(Tx, name, spy)
    await a.get_records_by_connector_external_ids("jira-1", ["jira-sprint-10000-1", "jira-sprint-10000-2", "jira-sprint-10000-1"])
    # All of them in one statement, through the index-served vetted read.
    assert [s.split("pipeshub:graph.")[1].split(" ")[0] for s in sent if "pipeshub:graph." in s] == ["records_by_external_ids"]


async def test_a_live_record_behind_a_full_probe_of_deleted_ones_is_found(pg_db) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("by-external-ids"), pg_db), new_org())
    await p.batch_upsert_nodes([_record(p.org, f"d{i:03}", "x-1", "jira-1", deleted=True) for i in range(100)], CollectionNames.RECORDS.value)
    assert await p.get_records_by_connector_external_ids("jira-1", ["x-1"]) == {}
    await p.batch_upsert_nodes([_record(p.org, "live", "x-1", "jira-1")], CollectionNames.RECORDS.value)
    assert {k: r.id for k, r in (await p.get_records_by_connector_external_ids("jira-1", ["x-1"])).items()} == {"x-1": "live"}
