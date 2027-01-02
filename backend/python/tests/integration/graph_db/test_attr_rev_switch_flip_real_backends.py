"""Turning the store-clock switch (``attr_rev.ATTR_REV_WRITE``) on with no connector on ``SOURCE_ATTRIBUTE_WRITERS``, then off
again and on again, on a real Neo4j, ArangoDB and PostgreSQL.

Each phase re-upserts the same Jira tickets (they carry source attribute values, as a connector's records do) and deletes one
more record:

- every record reads the same through the record API in every phase, and none stores a value (the list is empty);
- a delete writes a deletion log row only while the switch is on;
- ``attrRev`` moves only while the switch is on (on ArangoDB also while it is off again: a build with the switch off keeps the
  computed values it finds), and it never goes back, so a claim writer's compare-and-set after a rollback and a roll forward
  reads the counter it left.

The phases are the releases an install runs: the one before the switch (ArangoDB without the computed values), the one that
turns it on (``ensure_schema`` adds them), a rollback to the one before (the flag off, the computed values left in place), and
the roll forward.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.models import entities
from app.models.entities import RecordType, TicketRecord
from app.services.graph_db import attr_rev
from app.services.graph_db.common.utils import api_record
from tests.integration.graph_db.test_attr_rev_write_cost_real_backends import (
    _arango_computed_values,
)
from tests.integration.graph_db.test_claim_writes_real_backends import store_with_claims

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("attr-rev-switch-flip-it")

RECORDS = CollectionNames.RECORDS.value
#: The release an install runs in each phase: whether the switch is on, and whether ArangoDB holds the computed values.
PHASES = (("before", False, False), ("on", True, True), ("rolled_back", False, True), ("on_again", True, True))
#: Fields a store sets on each write of a document whatever the switch says (ArangoDB's revision).
_STORE_REVISION = ("_rev",)


def _ticket(org: str, key: str) -> TicketRecord:
    return TicketRecord(
        id=key, org_id=org, record_name="Issue", external_record_id=f"ext-{key}", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=f"conn-{org}",
        record_type=RecordType.TICKET, indexing_status="COMPLETED", priority="HIGH",
        source_attributes={f"conn-{org}/customfield_10050": "High"}, source_updated_at=5,
        created_at=1_700_000_000_000, updated_at=1_700_000_000_000, source_created_at=1_700_000_000_000,
    )


async def _answers(provider: Any, org: str, keys: list[str]) -> dict[str, dict[str, Any]]:  # noqa: ANN401
    out = {}
    for key in keys:
        node = await provider.get_document(key, RECORDS)
        assert node is not None, key
        out[key] = {k: v for k, v in api_record(node).items() if k not in _STORE_REVISION}
    return out


async def _revs(provider: Any, org: str) -> dict[str, Any]:  # noqa: ANN401
    nodes = await provider.get_nodes_by_filters(RECORDS, {"orgId": org}, raise_on_error=True)
    return {n["_key"]: n for n in nodes}


@pytest.mark.parametrize("backend", ["neo4j", "arango", "postgres"])
async def test_the_switch_changes_no_answer_and_rolls_back_safely(backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    async with store_with_claims(backend, monkeypatch) as (provider, org):
        original = await _arango_computed_values(provider) if backend == "arango" else []
        ours = {cv["name"] for cv in attr_rev.ATTR_REV_COMPUTED_VALUES}
        others = [cv for cv in original if cv.get("name") not in ours]
        keys = [str(uuid.uuid4()) for _ in range(3)]
        records = [_ticket(org, k) for k in keys]
        first: dict[str, dict[str, Any]] | None = None
        last_rev: dict[str, int] = {}
        logged = 0
        try:
            for phase, on, computed in PHASES:
                monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", on)
                if backend == "arango":
                    await _arango_computed_values(provider, put=others + attr_rev.ATTR_REV_COMPUTED_VALUES if computed else others)
                await provider.batch_upsert_records(records)
                doomed = str(uuid.uuid4())
                await provider.batch_upsert_records([_ticket(org, doomed)])
                await provider.delete_nodes_and_edges([doomed], RECORDS)
                assert await provider.get_document(doomed, RECORDS) is None

                answers = await _answers(provider, org, keys)
                first = first or answers
                moved = sorted({f for k in keys for f in {*answers[k], *first[k]} if answers[k].get(f) != first[k].get(f)})
                assert not moved, f"{backend} {phase}: the record API answer moved in {moved}"
                stored = await _revs(provider, org)
                assert sorted(stored) == sorted(keys)
                assert all(not n.get("sourceAttributes") and not n.get("valuesAsOf") for n in stored.values()), phase

                rows = await provider.read_deletion_log(org, since_ms=0, limit=10_000)
                assert len(rows) - logged == (1 if on else 0), f"{backend} {phase}: deletion log rows {len(rows)} after {logged}"
                logged = len(rows)

                revs = {k: n.get("attrRev") for k, n in stored.items()}
                bumps = on or (backend == "arango" and computed)
                for key, rev in revs.items():
                    before = last_rev.get(key)
                    if bumps:
                        assert isinstance(rev, int) and rev > (before or 0), f"{backend} {phase}: attrRev {before} -> {rev}"
                    else:
                        assert rev == before, f"{backend} {phase}: attrRev {before} -> {rev} with the switch off"
                    if rev is not None:
                        last_rev[key] = rev
                    if bumps:
                        assert isinstance(stored[key].get("changedAt"), int), f"{backend} {phase}: no changedAt"
                logger.warning("attr_rev.flip backend=%s phase=%s on=%s computed=%s attr_rev=%s deletion_rows=%d",
                               backend, phase, on, computed, sorted({str(r) for r in revs.values()}), logged)
        finally:
            if backend == "arango":
                await _arango_computed_values(provider, put=original)
