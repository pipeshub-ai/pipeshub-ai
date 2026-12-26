"""Version times across an upgrade and a rollback, with the previous release's own code in the middle.

Phase A (this build): a connector writes three records: one with a version time (revision r1), one owing a read, one
plain. Phase B (the previous release, its own processor and start-up schema step): it writes the same records again: a
content change to r2 on the timed one, a metadata rewrite at the same revision on the owed one, a rewrite of the plain
one. Phase C (this build): no stale time is served, the runner finds the moved record and reads all three, and the
stored record schema was not narrowed.

Phase B runs inside the previous release's checkout, so this module imports nothing at module level that the release
lacks; phases A and C import this build's names where they run. State passes between phases as JSON in
``$VERSION_TIME_UPGRADE_STATE``. Driven by ``.github/workflows/version-time-upgrade.yml``.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.models.entities import FileRecord, RecordType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService

logger = logging.getLogger("version-time-upgrade")
SAVED = 1_780_000_000_000
READ = SAVED + 1
MODIFIED = 1_785_000_000_000
NAMES = ("timed", "owed", "plain")
PHASE_ENV = "VERSION_TIME_UPGRADE_PHASE"


def phase() -> str:
    """The phase this run is: A, B or C. Unset skips (a plain local ``pytest``); the workflow fails on any skip."""
    import pytest

    value = os.environ.get(PHASE_ENV, "")
    if not value:
        pytest.skip(f"set {PHASE_ENV} to A, B or C (.github/workflows/version-time-upgrade.yml)")
    if value not in ("A", "B", "C"):
        raise AssertionError(f"{PHASE_ENV} must be A, B or C")
    return value


def _processor(graph: Any, org_id: str) -> DataSourceEntitiesProcessor:  # noqa: ANN401
    p = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    p.org_id = org_id
    producer = MagicMock()
    producer.send_messages = AsyncMock(side_effect=lambda topic, messages, **_: [True] * len(messages))
    producer.send_message = AsyncMock(return_value=True)
    p.messaging_producer = producer
    return p


def _file(org_id: str, connector_id: str, rid: str, name: str, rev: str, **extra: Any) -> FileRecord:  # noqa: ANN401
    now = get_epoch_timestamp_in_ms()
    return FileRecord(
        id=rid, org_id=org_id, record_name=name, record_type=RecordType.FILE,
        external_record_id=f"{name}-{connector_id}", external_revision_id=rev, version=0,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE_WORKSPACE, connector_id=connector_id,
        created_at=now, updated_at=now, source_created_at=MODIFIED, source_updated_at=MODIFIED, is_file=True,
        mime_type=MimeTypes.PDF.value, indexing_status=ProgressStatus.COMPLETED.value, **extra,
    )


def _state_path(tag: str) -> str:
    return os.path.join(os.environ["VERSION_TIME_UPGRADE_STATE"], f"version-time-upgrade-{tag}.json")


def load(tag: str) -> dict:
    with open(_state_path(tag)) as f:
        return json.load(f)


async def stored(graph: Any, connector_id: str, name: str) -> dict:  # noqa: ANN401
    rec = await graph.get_record_by_external_id(connector_id, f"{name}-{connector_id}")
    assert rec is not None, name
    doc = await graph.get_document(rec.id, CollectionNames.RECORDS.value)
    assert doc is not None, name
    return {**doc, "_key": doc.get("_key") or doc.get("id")}


async def record_schema_rule(graph: Any) -> str | None:  # noqa: ANN401
    """ArangoDB only: the stored record schema's generation comment (None on other stores)."""
    client = getattr(graph, "http_client", None)
    if client is None:
        return None
    schema = await client.get_collection_schema(CollectionNames.RECORDS.value)
    return ((schema or {}).get("rule") or {}).get("$comment")


async def phase_a(graph: Any, tag: str, org_id: str | None = None) -> None:  # noqa: ANN401
    from app.connectors.core.base.version_time import mark_version_time_pending

    run = uuid.uuid4().hex[:10]
    org, conn = org_id or f"org-{run}", f"drive-{run}"
    assert await graph.batch_upsert_nodes(
        [{"id": conn, "orgId": org, "name": "Drive", "type": Connectors.GOOGLE_DRIVE_WORKSPACE.value,
          "appGroup": "Google Workspace", "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
        collection=CollectionNames.APPS.value,
    )
    p = _processor(graph, org)
    ids = {n: str(uuid.uuid4()) for n in NAMES}
    await p.on_new_records([(_file(org, conn, ids["timed"], "timed", "r1", source_version_at=SAVED, source_version_revision="r1"), [])])
    owed = _file(org, conn, ids["owed"], "owed", "r1")
    mark_version_time_pending(owed)
    await p.on_new_records([(owed, [])])
    await p.on_new_records([(_file(org, conn, ids["plain"], "plain", "r1"), [])])
    with open(_state_path(tag), "w") as f:
        json.dump({"org": org, "conn": conn, **ids, "rule": await record_schema_rule(graph)}, f)


async def phase_b(graph: Any, tag: str) -> None:  # noqa: ANN401
    """On the previous release's code."""
    s = load(tag)
    p = _processor(graph, s["org"])
    await p.on_new_records([(_file(s["org"], s["conn"], s["timed"], "timed", "r2"), [])])
    await p.on_record_metadata_update(_file(s["org"], s["conn"], s["owed"], "owed", "r1"))
    await p.on_new_records([(_file(s["org"], s["conn"], s["plain"], "plain", "r1"), [])])
    docs = {n: await stored(graph, s["conn"], n) for n in NAMES}
    assert docs["timed"]["externalRevisionId"] == "r2" and docs["owed"]["externalRevisionId"] == "r1"
    # The previous release leaves the keys it does not know as they were.
    assert docs["timed"].get("sourceVersionRevisionId") == "r1" and docs["owed"].get("sourceVersionPendingAt") is not None


async def phase_c(graph: Any, tag: str) -> None:  # noqa: ANN401
    import fakeredis.aioredis

    from app.connectors.core.base.version_time import VersionRead
    from app.connectors.core.sync.version_time_runner import run_version_times
    from app.models.source_dates import VersionTimeState, version_time_state
    from app.services.graph_db.common.utils import api_record

    s = load(tag)
    timed = await stored(graph, s["conn"], "timed")
    assert "sourceVersionTimestamp" not in api_record(timed), "a time read for r1 was served for r2"
    assert version_time_state(timed) is VersionTimeState.PENDING

    class Reader:
        def __init__(self) -> None:
            self.asked: list[str] = []

        def version_time_budget_key(self) -> str:
            return "upgrade:test"

        async def read_version_time(self, doc: dict) -> VersionRead:
            self.asked.append(doc["_key"])
            return VersionRead(VersionTimeState.TIME, READ)

    reader = Reader()
    summary = await run_version_times(reader, s["conn"], graph, redis=fakeredis.aioredis.FakeRedis(decode_responses=True))
    assert summary is not None and summary["pending"] == 0, summary
    after = {n: await stored(graph, s["conn"], n) for n in NAMES}
    assert sorted(reader.asked) == sorted(s[n] for n in NAMES)
    for name, rev in (("timed", "r2"), ("owed", "r1"), ("plain", "r1")):
        assert version_time_state(after[name]) is VersionTimeState.TIME, name
        assert after[name]["sourceVersionRevisionId"] == rev and api_record(after[name])["sourceVersionTimestamp"] == READ, name
    # The previous release's start-up schema step did not narrow the record schema this build stored.
    assert await record_schema_rule(graph) == s["rule"]
