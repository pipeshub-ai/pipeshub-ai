"""The sync's duplicate and revision lookups go through the vetted reads of graph_0043 (row-level security keeps a plain statement from their expression
indexes), and fall back to the plain statement when a read cannot answer whole. Their results are covered by test_lookups, test_records and test_sync_state.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging

import pytest

from app.core.db.uow import Tx

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    for name in ("fetch", "fetchrow", "fetchval"):
        real = getattr(Tx, name)

        async def spy(self, sql, *args, _real=real) -> object:
            sent.append(sql)
            return await _real(self, sql, *args)
        monkeypatch.setattr(Tx, name, spy)
    return sent


def _key(d: dict) -> str:
    return d.get("id") or d.get("_key")


def _labels(sent: list[str]) -> list[str]:
    return [s.split("pipeshub:graph.")[1].split(" ")[0] for s in sent if "pipeshub:graph." in s]


async def _record(p: OrgBound, key: str, **fields: object) -> None:
    await p.batch_upsert_nodes([{"_key": key, "orgId": p.org, "recordName": key.upper(), "externalRecordId": f"x-{key}", "connectorId": "c1",
                                 "recordType": "FILE", "version": 1, "origin": "CONNECTOR", "connectorName": "GITHUB", "mimeType": "text/plain",
                                 "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "indexingStatus": "QUEUED", **fields}], "records")


async def test_the_revision_lookup_reads_the_vetted_read_and_answers_by_visibility(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("sync"), pg_db), new_org())
    await _record(p, "r1", externalRevisionId="rev1")
    sent = _spy(monkeypatch)
    assert (await p.get_record_by_external_revision_id("c1", "rev1")).id == "r1"
    assert await p.get_record_by_external_revision_id("c1", "rev2") is None
    assert _labels(sent) == ["record_by_external_revision", "record_by_external_revision"]
    sent.clear()
    assert await p.get_record_by_external_revision_id("c1", "r" * 3000) is None        # longer than the function takes: the plain statement
    assert _labels(sent) == ["get_record_by_external_revision_id"]


async def test_a_full_page_of_one_revision_is_read_by_the_plain_statement(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("sync"), pg_db), new_org())
    await _record(p, "r1", externalRevisionId="rev1")
    sent = _spy(monkeypatch)
    monkeypatch.setattr("app.services.graph_db.postgres.records._RECORD_BY_REVISION_PAGE", 0)       # a page can never be short
    assert (await p.get_record_by_external_revision_id("c1", "rev1")).id == "r1"
    assert _labels(sent) == ["record_by_external_revision", "get_record_by_external_revision_id"]


async def test_the_duplicate_checks_narrow_their_statements_to_the_checksum_candidates(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("sync"), pg_db), new_org())
    await _record(p, "a", md5Checksum="m1", indexingStatus="COMPLETED")
    await _record(p, "b", md5Checksum="m1")
    await _record(p, "c", md5Checksum="m2")
    sent = _spy(monkeypatch)
    assert [d.get("id") or d.get("_key") for d in await p.find_duplicate_records("a", "m1", p.org)] == ["b"]
    assert _key(await p.find_next_queued_duplicate("a")) == "b"
    assert "records_by_md5" in _labels(sent)
    assert all("ANY($" in s for s in sent if "find_duplicate_records" in s or "find_next_queued_duplicate */" in s)
    sent.clear()
    assert await p.find_duplicate_records("a", "m-none", p.org) == []          # no candidate: the statement is not sent
    assert _labels(sent) == ["records_by_md5"]


async def test_a_full_page_of_one_checksum_runs_the_statement_unnarrowed(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("sync"), pg_db), new_org())
    await _record(p, "a", md5Checksum="m1", indexingStatus="COMPLETED")
    await _record(p, "b", md5Checksum="m1")
    sent = _spy(monkeypatch)
    monkeypatch.setattr("app.services.graph_db.postgres.base._RECORDS_BY_MD5_PAGE", 1)
    assert [d.get("id") or d.get("_key") for d in await p.find_duplicate_records("a", "m1", p.org)] == ["b"]
    assert not any("ANY($" in s for s in sent if "find_duplicate_records" in s)
