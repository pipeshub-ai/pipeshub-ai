"""The two flags the stranded sweep's seeks are keyed on: ``deferralPending`` (a rate-limit wait is pending) and ``strandRepublish`` (an upload the sweep may re-send).

Each is written by exactly the writers listed here: a static scan of ``app/`` finds every place that names the field, and fails on one that is not listed, so a
new writer is a decision and not an accident. The behaviours: the handler's deferral sets the flag and clears it with the wait, the sweep's claim clears it and
never writes ``retryNotBefore``, a restore, a push and a replaced file set ``strandRepublish``.
"""
from __future__ import annotations

import re
from pathlib import Path

from app.modules.indexing.rate_limit_deferral import (
    DEFERRAL_PENDING_FIELD,
    DeferralPlan,
    cleared_deferral,
    deferral_updates,
)
from app.services.graph_db.common.utils import STRAND_REPUBLISH_FIELD

APP = Path(__file__).resolve().parents[2] / "app"


def _files_naming(*names: str) -> set[str]:
    pattern = re.compile("|".join(re.escape(n) for n in names))
    return {str(p.relative_to(APP)) for p in APP.rglob("*.py") if pattern.search(p.read_text())}


def test_the_deferral_flag_is_written_by_the_deferral_the_claim_and_the_clearing_only() -> None:
    assert _files_naming("deferralPending", "DEFERRAL_PENDING_FIELD") == {
        "modules/indexing/rate_limit_deferral.py",       # set with the wait (deferral_updates), cleared with it (cleared_deferral)
        "indexing_main.py",                               # the sweep's claim that re-sends the record clears it
        "schema/arango/documents.py",                     # the field's schema
        "services/graph_db/common/utils.py",              # INTERNAL_RECORD_FIELDS: never returned by the API
        "services/graph_db/neo4j/neo4j_provider.py",      # the index's definition
        "services/graph_db/arango/arango_http_provider.py",
        "modules/indexing/waiting_backfill.py",           # the backfill sets it where a wait is pending and the record was written without it
        "services/graph_db/interface/graph_db_provider.py",   # mark_waiting_records(..., deferring): the contract of that write
        "services/graph_db/postgres/records.py",          # its PostgreSQL statement
    }


def test_the_upload_flag_is_written_by_a_push_and_a_replaced_file_only() -> None:
    assert _files_naming("strandRepublish", "STRAND_REPUBLISH_FIELD", "strand_republish") == {
        "services/graph_db/common/utils.py",              # the name
        "connectors/sources/localKB/push/service.py",     # a push (create and a new content version)
        "connectors/sources/localKB/handlers/kb_service.py",   # a replaced file, whose bytes are stored before the save
        "modules/indexing/record_republish.py",           # the sweep's rule reads it
        "models/entities.py",                             # the record's field, written only when set
        "schema/arango/documents.py",
        "services/graph_db/neo4j/neo4j_provider.py",
        "services/graph_db/arango/arango_http_provider.py",
        "services/graph_db/postgres/records.py",          # the plain fallback's read of the flag (a long connector id), never a write
    }


def test_a_deferral_sets_the_flag_with_the_wait_and_clearing_it_removes_the_flag_with_the_wait() -> None:
    updates = deferral_updates(DeferralPlan(not_before_ms=61_000, since_ms=1_000, give_up=False), reason="rate limited", record={}, now_ms=1_000)
    assert updates[DEFERRAL_PENDING_FIELD] is True and updates["retryNotBefore"] == 61_000
    assert cleared_deferral() == {"retryNotBefore": None, "rateLimitedSince": None, DEFERRAL_PENDING_FIELD: None}


def test_the_record_model_writes_the_upload_flag_only_when_it_is_set() -> None:
    from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
    from app.models.entities import FileRecord, RecordType

    def record(**extra: object) -> FileRecord:
        return FileRecord(
            id="r1", org_id="o", record_name="n", record_type=RecordType.FILE, external_record_id="e", version=0, origin=OriginTypes.UPLOAD,
            connector_name=Connectors.KNOWLEDGE_BASE, connector_id="kb", indexing_status=ProgressStatus.NOT_STARTED.value, is_file=True, extension=None,
            mime_type="text/plain", **extra,
        )

    assert "strandRepublish" not in record().to_arango_base_record()
    assert record(strand_republish=True).to_arango_base_record()["strandRepublish"] is True
    assert STRAND_REPUBLISH_FIELD == "strandRepublish"


def test_both_push_actions_stamp_the_upload_flag_where_they_make_the_upload_eligible() -> None:
    push = (APP / "connectors/sources/localKB/push/service.py").read_text()
    assert "indexing_status=ProgressStatus.NOT_STARTED.value, strand_republish=True" in push           # a create
    assert "record.strand_republish = True\n            record.indexing_status = ProgressStatus.NOT_STARTED.value" in push   # a new content version


def test_a_replaced_file_stamps_the_upload_flag_in_its_own_save() -> None:
    save = (APP / "connectors/sources/localKB/handlers/kb_service.py").read_text()
    assert save.count("strand_republish") == 1
    before, after = save.split("record.strand_republish = True")
    assert before.rindex("if file_metadata is not None:") > before.rindex("async def update_record(")   # only where new bytes were stored
    assert "record.indexing_status = ProgressStatus.NOT_STARTED.value" in after.split("await processor.on_record_content_update(record)")[0]
