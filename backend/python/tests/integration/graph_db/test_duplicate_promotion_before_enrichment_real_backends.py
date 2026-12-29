# ruff: noqa: ANN204, ANN401
"""A duplicate copy is promoted when its twin is indexed, and carries what it still owes.

The promotion's one statement writes COMPLETED, the vrid and the owed-enrichment markers together, whatever
state the twin's classification is in. The follower settle is a fenced CAS on the revision and the marker. The
stage-state row carries the follower chain's progress, fenced on ``(attempt, followersAfterKey)``. Every case
runs on Neo4j and ArangoDB (the PostgreSQL cases are in ``postgres/test_duplicate_promotion_before_enrichment.py``).

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL,
ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org
from app.modules.indexing.record_diagnostics import write_with_revision_rule
from app.modules.pipeline.followers import (
    FollowerEnrichment,
    FollowerSweep,
    RepresentativePicker,
)
from app.modules.pipeline.models import Priority, StageJob, StageState
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.copy_fence import CopyFence, CopyFenceError
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_GRACE_MS,
    OWED_FIELDS,
    OWED_SINCE_FIELD,
    REVISION_BOUND_FIELDS,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.resource_governor.models import ParseTier
from app.utils.user_errors import CONNECTOR_OFF, ENRICHMENT_FAILED
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "duplicate_promotion_before_enrichment_it"
RECORDS = CollectionNames.RECORDS.value
STAGES = CollectionNames.STAGE_STATES.value
TOPICS = CollectionNames.TOPICS.value
BELONGS_TO_TOPIC = CollectionNames.BELONGS_TO_TOPIC.value
CLASSIFY_OWED, CLASSIFY_DUE = OWED_FIELDS["classify"]
ENTITIES_OWED, ENTITIES_DUE = OWED_FIELDS["entities"]
REV = "rev-1"

logger = logging.getLogger("duplicate-promotion-before-enrichment-it")


@pytest.fixture(params=["neo4j", "arango"])
async def world(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[IGraphDBProvider, str]]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB)
            )
            await provider.ensure_pipeline_schema()
            if isinstance(provider, ArangoHTTPProvider):
                await provider._ensure_indexes()
            if isinstance(provider, Neo4jProvider):
                # A store that already held the schema may predate the owed-copy indexes.
                for query in provider._generate_performance_indexes():
                    if "dueat" in query.lower():
                        await provider.client.execute_query(query)
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        run = uuid.uuid4().hex[:10]

        async def remove() -> None:
            # Each cleanup query has its own boundary: a failed one must not skip the others.
            if isinstance(provider, Neo4jProvider):
                with contextlib.suppress(Exception):
                    await provider.client.execute_query(
                        "MATCH (n) WHERE n.id ENDS WITH $run OR n.orgId ENDS WITH $run DETACH DELETE n",
                        parameters={"run": run},
                    )
                return
            with contextlib.suppress(Exception):
                await provider.http_client.execute_aql(
                    f"FOR e IN {BELONGS_TO_TOPIC} FILTER CONTAINS(e._from, @run) REMOVE e IN {BELONGS_TO_TOPIC}", {"run": run},
                )
            for collection in (RECORDS, STAGES, TOPICS, CollectionNames.APPS.value):
                with contextlib.suppress(Exception):
                    await provider.http_client.execute_aql(
                        "FOR d IN @@c FILTER CONTAINS(d._key, @run) OR (d.orgId != null AND CONTAINS(d.orgId, @run)) "
                        "REMOVE d IN @@c",
                        {"@c": collection, "run": run},
                    )

        cleanup.push_async_callback(remove)
        yield provider, run


def _record(key: str, org: str, **fields: Any) -> dict[str, Any]:
    return {
        "id": key, "orgId": org, "recordName": key, "externalRecordId": f"ext-{key}", "recordType": "FILE",
        "origin": "CONNECTOR", "connectorName": "WEB", "connectorId": f"conn-{org}", "version": 0,
        "isDeleted": False, "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "md5Checksum": "md5-" + org,
        "sizeInBytes": 10, **fields,
    }


class _bound:
    """The owed-copy writes are org-scoped (the ambient org); a test names a record, so run each in that record's org."""

    def __init__(self, provider: IGraphDBProvider) -> None:
        self._provider = provider

    def __getattr__(self, name: str):
        method = getattr(self._provider, name)

        async def call(record_id: str, *args: Any, **kwargs: Any) -> Any:
            document = await self._provider.get_document(record_id, RECORDS)
            org = (document or {}).get("orgId") or "org-unknown"
            with for_org(org, job="dup-test"):
                return await method(record_id, *args, **kwargs)

        return call


async def _put(provider: IGraphDBProvider, *records: dict[str, Any]) -> None:
    assert await provider.batch_upsert_nodes(list(records), collection=RECORDS)


async def _get(provider: IGraphDBProvider, key: str) -> dict[str, Any]:
    doc = await provider.get_document(key, RECORDS)
    assert doc is not None, key
    return doc


def _present(doc: dict[str, Any], *fields: str) -> list[str]:
    """The fields the stored document still holds: a cleared marker is absent, never false or null."""
    return [name for name in fields if name in doc and doc[name] is not None]


async def _owed_copy(provider: IGraphDBProvider, key: str, org: str, **fields: Any) -> None:
    now = int(time.time() * 1000)
    row = {
        "indexingStatus": "COMPLETED", "extractionStatus": "NOT_STARTED", "contentRev": REV,
        "virtualRecordId": f"vr-{org}", "hasIndexedCopy": True,
        CLASSIFY_OWED: True, CLASSIFY_DUE: now + 1000, ENTITIES_OWED: True, ENTITIES_DUE: now + 1000, OWED_SINCE_FIELD: now, **fields,
    }
    await _put(provider, _record(key, org, **{k: v for k, v in row.items() if v is not None}))


# ---- the promotion statement -------------------------------------------------------------------------------


@pytest.mark.parametrize("twin_extraction", ["QUEUED", "IN_PROGRESS", "PAUSED", "NOT_STARTED", "COMPLETED"])
async def test_promotion_writes_status_vrid_and_markers_in_one_statement_whatever_the_twin_enrichment(
    world, twin_extraction: str
) -> None:
    provider, run = world
    org = f"org-{twin_extraction.lower()}-{run}"
    await _put(
        provider,
        _record(f"twin-{run}", org, indexingStatus="COMPLETED", extractionStatus=twin_extraction, virtualRecordId=f"vr-{org}",
                contentRev=f"rev-{org}"),
        _record(f"copy-a-{run}", org, indexingStatus="QUEUED", extractionStatus="NOT_STARTED"),
        _record(f"copy-b-{run}", org, indexingStatus="QUEUED", extractionStatus="NOT_STARTED"),
    )
    before = int(time.time() * 1000)

    promoted = await provider.update_queued_duplicates_status(
        f"twin-{run}", "COMPLETED", f"vr-{org}", entities_owed=True,
        run_md5=f"md5-{org}",
    )

    assert promoted == 2, "a twin whose classification is pending no longer holds its copies back"
    for name in ("a", "b"):
        copy = await _get(provider, f"copy-{name}-{run}")
        assert copy["indexingStatus"] == "COMPLETED"
        assert copy["virtualRecordId"] == f"vr-{org}"
        assert copy["hasIndexedCopy"] is True
        assert copy["extractionStatus"] == "NOT_STARTED"
        assert copy["contentRev"] == f"rev-{org}", "the copy follows its twin's revision: followers find it by (vrid, rev)"
        assert copy[CLASSIFY_OWED] is True and copy[ENTITIES_OWED] is True
        for due in (CLASSIFY_DUE, ENTITIES_DUE):
            assert before + DUPLICATE_RECONCILE_GRACE_MS <= copy[due] <= int(time.time() * 1000) + DUPLICATE_RECONCILE_GRACE_MS
        assert "lastExtractionTimestamp" not in copy or copy["lastExtractionTimestamp"] is None
    # The twin's bookkeeping is armed in its own, earlier write.
    armed = await _get(provider, f"twin-{run}")
    assert armed["duplicateReconcilePending"] is True
    assert armed["duplicateReconcileToken"] == 1, "every arm increments the token the clears compare"


async def test_promotion_owes_no_classification_for_a_deferred_twin_and_no_entities_when_disabled(world) -> None:
    provider, run = world
    org = f"org-deferred-{run}"
    await _put(
        provider,
        _record(f"twin-{run}", org, indexingStatus="COMPLETED", extractionStatus="NOT_STARTED", extractionDeferred=True,
                virtualRecordId=f"vr-{org}"),
        _record(f"copy-{run}", org, indexingStatus="QUEUED", extractionStatus="NOT_STARTED"),
    )

    assert await provider.update_queued_duplicates_status(f"twin-{run}", "COMPLETED", f"vr-{org}", run_md5=f"md5-{org}") == 1

    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == "NOT_STARTED"
    assert _present(copy, CLASSIFY_OWED, CLASSIFY_DUE, ENTITIES_OWED, ENTITIES_DUE) == []


async def test_promotion_touches_only_queued_rows_of_the_org_and_not_a_refresh_intent_copy(world) -> None:
    provider, run = world
    org = f"org-scope-{run}"
    await _put(
        provider,
        _record(f"twin-{run}", org, indexingStatus="COMPLETED", extractionStatus="QUEUED", virtualRecordId=f"vr-{org}"),
        _record(f"queued-{run}", org, indexingStatus="QUEUED"),
        _record(f"busy-{run}", org, indexingStatus="IN_PROGRESS"),
        _record(f"refresh-{run}", org, indexingStatus="QUEUED", refreshIntentId="intent-1"),
        _record(f"other-org-{run}", f"other-{org}", indexingStatus="QUEUED", md5Checksum="md5-" + org),
    )

    assert await provider.update_queued_duplicates_status(f"twin-{run}", "COMPLETED", f"vr-{org}", run_md5=f"md5-{org}") == 1

    assert (await _get(provider, f"queued-{run}"))[CLASSIFY_OWED] is True
    for untouched in ("busy", "refresh", "other-org"):
        doc = await _get(provider, f"{untouched}-{run}")
        assert _present(doc, CLASSIFY_OWED, ENTITIES_OWED) == [], untouched
        assert doc.get("virtualRecordId") != f"vr-{org}", untouched


@pytest.mark.parametrize(("status", "extraction"), [("EMPTY", "EMPTY"), ("PASSWORD_PROTECTED", "SKIPPED"), ("FAILED", "FAILED")])
async def test_promotion_to_a_terminal_non_indexed_status_owes_nothing(world, status: str, extraction: str) -> None:
    provider, run = world
    org = f"org-{status.lower()}-{run}"
    await _put(
        provider,
        _record(f"twin-{run}", org, indexingStatus=status, extractionStatus="QUEUED"),
        _record(f"copy-{run}", org, indexingStatus="QUEUED"),
    )

    assert await provider.update_queued_duplicates_status(f"twin-{run}", status, f"vr-{org}", entities_owed=True, run_md5=f"md5-{org}") == 1

    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == extraction
    assert _present(copy, CLASSIFY_OWED, ENTITIES_OWED) == []


# ---- the fenced settle -------------------------------------------------------------------------------------


async def test_settle_removes_the_marker_and_its_due_time_and_leaves_the_other_stage(world) -> None:
    provider, run = world
    org = f"org-settle-{run}"
    await _owed_copy(provider, f"copy-{run}", org)

    assert await _bound(provider).settle_owed_copy(
        f"copy-{run}", REV, "classify", {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5}
    )

    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == "COMPLETED" and copy["lastExtractionTimestamp"] == 5
    assert _present(copy, CLASSIFY_OWED, CLASSIFY_DUE) == [], "a cleared marker is absent, not false"
    assert copy[ENTITIES_OWED] is True and copy[ENTITIES_DUE] is not None
    assert not await _bound(provider).settle_owed_copy(f"copy-{run}", REV, "classify", {"extractionStatus": "FAILED"}), (
        "the marker is gone: a second settle is a no-op"
    )
    assert (await _get(provider, f"copy-{run}"))["extractionStatus"] == "COMPLETED"


async def test_settle_is_a_no_op_when_the_copy_moved_to_another_revision(world) -> None:
    provider, run = world
    org = f"org-moved-{run}"
    await _owed_copy(provider, f"copy-{run}", org, contentRev="rev-2")

    assert not await _bound(provider).settle_owed_copy(f"copy-{run}", REV, "classify", {"extractionStatus": "COMPLETED"})

    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == "NOT_STARTED" and copy[CLASSIFY_OWED] is True


async def test_settle_is_a_no_op_while_the_copy_is_not_completed(world) -> None:
    provider, run = world
    org = f"org-notdone-{run}"
    await _owed_copy(provider, f"copy-{run}", org, indexingStatus="IN_PROGRESS")

    assert not await _bound(provider).settle_owed_copy(f"copy-{run}", REV, "classify", {"extractionStatus": "COMPLETED"})
    assert (await _get(provider, f"copy-{run}"))["extractionStatus"] == "NOT_STARTED"


async def test_a_failed_outcome_keeps_the_marker_and_removes_only_its_due_time(world) -> None:
    provider, run = world
    org = f"org-failed-{run}"
    await _owed_copy(provider, f"copy-{run}", org)

    assert await _bound(provider).settle_owed_copy(
        f"copy-{run}", REV, "classify", {"extractionStatus": "FAILED", "reason": "boom"}, keep_marker=True
    )

    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == "FAILED" and copy[CLASSIFY_OWED] is True
    assert _present(copy, CLASSIFY_DUE) == []
    assert await _bound(provider).settle_owed_copy(f"copy-{run}", REV, "classify", {"extractionStatus": "COMPLETED"}), (
        "a later success of the revision still settles it"
    )


async def test_set_owed_due_time_is_fenced_on_the_revision_and_the_marker(world) -> None:
    provider, run = world
    org = f"org-due-{run}"
    await _owed_copy(provider, f"copy-{run}", org)

    assert await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", 12345)
    assert (await _get(provider, f"copy-{run}"))[CLASSIFY_DUE] == 12345
    assert not await _bound(provider).set_owed_due_time(f"copy-{run}", "rev-2", "classify", 99)
    assert await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", None)
    assert _present(await _get(provider, f"copy-{run}"), CLASSIFY_DUE) == []
    assert await _bound(provider).settle_owed_copy(f"copy-{run}", REV, "classify", {"extractionStatus": "COMPLETED"})
    assert not await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", 7), "no marker, no due time"
    assert _present(await _get(provider, f"copy-{run}"), CLASSIFY_DUE) == []


async def test_a_due_time_removal_acts_only_on_the_due_value_it_read(world) -> None:
    """A settle or an in-flight sweep that read the copy earlier must not erase a due time a
    follower wrote since."""
    provider, run = world
    org = f"org-expected-due-{run}"
    await _owed_copy(provider, f"copy-{run}", org, **{CLASSIFY_DUE: 100})
    await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", 200)  # a follower's write after the read of 100

    assert not await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", None, fence_due=True, expected_due_ms=100)
    assert not await _bound(provider).settle_owed_copy(
        f"copy-{run}", REV, "classify", {"extractionStatus": "FAILED"}, keep_marker=True, fence_due=True, expected_due_ms=100
    )
    copy = await _get(provider, f"copy-{run}")
    assert copy[CLASSIFY_DUE] == 200 and copy["extractionStatus"] == "NOT_STARTED"

    assert await _bound(provider).settle_owed_copy(
        f"copy-{run}", REV, "classify", {"extractionStatus": "FAILED"}, keep_marker=True, fence_due=True, expected_due_ms=200
    )
    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == "FAILED" and copy[CLASSIFY_OWED] is True and _present(copy, CLASSIFY_DUE) == []
    await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", 300)
    assert await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", None, fence_due=True, expected_due_ms=300)


async def test_a_null_read_of_the_due_time_means_must_be_absent(world) -> None:
    """Null case: a removal that read no due time must not erase one written since (null is a value,
    not "no fence"); with no due time stored, the same removal applies."""
    provider, run = world
    org = f"org-null-due-{run}"
    await _owed_copy(provider, f"copy-{run}", org)
    await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", None)  # the read found no due time
    await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", 500)  # a follower wrote one since

    assert not await _bound(provider).set_owed_due_time(
        f"copy-{run}", REV, "classify", None, fence_due=True, expected_due_ms=None
    )
    assert not await _bound(provider).settle_owed_copy(
        f"copy-{run}", REV, "classify", {"extractionStatus": "FAILED"}, keep_marker=True,
        fence_due=True, expected_due_ms=None,
    )
    copy = await _get(provider, f"copy-{run}")
    assert copy[CLASSIFY_DUE] == 500 and copy["extractionStatus"] == "NOT_STARTED"

    await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", None)  # absent again: the null read is current
    assert await _bound(provider).settle_owed_copy(
        f"copy-{run}", REV, "classify", {"extractionStatus": "FAILED"}, keep_marker=True,
        fence_due=True, expected_due_ms=None,
    )
    # No fence at all (the default) still compares nothing.
    await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", 900)
    assert await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", None)


async def test_orphaned_markers_are_removed_only_from_a_record_on_the_revision_that_is_not_completed(world) -> None:
    provider, run = world
    org = f"org-orphan-{run}"
    await _owed_copy(provider, f"on-{run}", org)
    await _owed_copy(provider, f"moved-{run}", org, contentRev="rev-2")
    await _owed_copy(provider, f"queued-{run}", org, indexingStatus="QUEUED")

    assert not await _bound(provider).remove_orphan_owed_markers(f"on-{run}", REV)
    assert not await _bound(provider).remove_orphan_owed_markers(f"moved-{run}", REV), "the markers of a newer revision are not the cleanup's to take"
    assert await _bound(provider).remove_orphan_owed_markers(f"queued-{run}", REV)

    for key in ("on", "moved"):
        assert (await _get(provider, f"{key}-{run}"))[CLASSIFY_OWED] is True
    assert _present(await _get(provider, f"queued-{run}"), *(n for pair in OWED_FIELDS.values() for n in pair)) == []


# ---- the revision rule -------------------------------------------------------------------------------------


async def test_a_revision_change_drops_every_revision_bound_field_in_the_same_write(world) -> None:
    provider, run = world
    org = f"org-rule-{run}"
    await _owed_copy(provider, f"copy-{run}", org, pageCount=3)

    assert await write_with_revision_rule(provider, f"copy-{run}", RECORDS, {"contentRev": "rev-2"})

    copy = await _get(provider, f"copy-{run}")
    assert copy["contentRev"] == "rev-2"
    assert _present(copy, *REVISION_BOUND_FIELDS) == []


async def test_the_same_revision_keeps_the_markers(world) -> None:
    provider, run = world
    org = f"org-keep-{run}"
    await _owed_copy(provider, f"copy-{run}", org, pageCount=3)

    assert await write_with_revision_rule(provider, f"copy-{run}", RECORDS, {"contentRev": REV, "reason": None})

    assert sorted(_present(await _get(provider, f"copy-{run}"), *REVISION_BOUND_FIELDS)) == sorted(REVISION_BOUND_FIELDS)


async def test_write_attempt_start_drops_the_markers_only_on_a_revision_change(world) -> None:
    provider, run = world
    org = f"org-attempt-{run}"
    await _owed_copy(provider, f"same-{run}", org, pageCount=3)
    await _owed_copy(provider, f"moved-{run}", org, pageCount=3)

    assert await provider.write_attempt_start(f"same-{run}", {"indexingStatus": "IN_PROGRESS", "contentRev": REV})
    assert await provider.write_attempt_start(f"moved-{run}", {"indexingStatus": "IN_PROGRESS", "contentRev": "rev-2"})

    assert sorted(_present(await _get(provider, f"same-{run}"), *REVISION_BOUND_FIELDS)) == sorted(REVISION_BOUND_FIELDS)
    assert _present(await _get(provider, f"moved-{run}"), *REVISION_BOUND_FIELDS) == []


# ---- the owed-copy queries ---------------------------------------------------------------------------------


async def test_owed_copies_of_a_revision_page_by_key_whatever_their_due_time(world) -> None:
    provider, run = world
    org = f"org-page-{run}"
    keys = [f"c{i}-{run}" for i in range(5)]
    for key in keys:
        await _owed_copy(provider, key, org)
    await _bound(provider).set_owed_due_time(keys[1], REV, "classify", None)  # a FAILED-kept copy has no due time
    await _owed_copy(provider, f"off-rev-{run}", org, contentRev="rev-2")
    await _owed_copy(provider, f"other-org-{run}", f"other-{org}", virtualRecordId=f"vr-{org}")
    await _owed_copy(provider, f"entities-only-{run}", org, **{CLASSIFY_OWED: None, CLASSIFY_DUE: None})

    first = await provider.owed_copies_for_revision(org, f"vr-{org}", REV, "classify", "", 2)
    second = await provider.owed_copies_for_revision(org, f"vr-{org}", REV, "classify", first[-1]["_key"], 10)

    assert [d["_key"] for d in first] == sorted(keys)[:2]
    assert [d["_key"] for d in second] == sorted(keys)[2:]
    entities = await provider.owed_copies_for_revision(org, f"vr-{org}", REV, "entities", "", 50)
    assert f"entities-only-{run}" in {d["_key"] for d in entities}


async def test_the_due_page_is_keyset_ordered_per_org_and_leaves_out_rows_not_yet_due(world) -> None:
    provider, run = world
    org = f"org-keyset-{run}"
    for i, due in enumerate([100, 100, 100, 200, 900]):
        await _owed_copy(provider, f"d{i}-{run}", org, **{CLASSIFY_DUE: due})
    await _owed_copy(provider, f"nodue-{run}", org, **{CLASSIFY_DUE: None})
    await _owed_copy(provider, f"other-{run}", f"other-{org}", **{CLASSIFY_DUE: 50})

    seen: list[str] = []
    after = None
    while page := await provider.owed_copies_due(org, "classify", 500, after, 2):
        seen += [d["_key"] for d in page]
        after = (page[-1][CLASSIFY_DUE], page[-1]["_key"])

    assert seen == [f"d{i}-{run}" for i in range(4)], "ordered by (dueAt, key); the row due at 900 and the one with no due time are not read"


# ---- the stage-state row: follower progress ----------------------------------------------------------------


def stage_document(org: str, **overrides: Any) -> dict[str, Any]:
    """A complete stage-state document, as the writer stores it."""
    job = StageJob(
        stage="classify", stage_version=1, org_id=org, virtual_record_id=f"vr-{uuid.uuid4().hex[:12]}", rev=REV,
        record_ids=("rec-1",), connector_id="conn-1", tier=ParseTier.LIGHT, priority=Priority.BULK, trigger="embed",
        text_digest="t", blocks_digest="b", text_chars=10, has_tables=False, has_images=False,
    )
    document = StageState.from_job(job, ProgressStatus.IN_PROGRESS, 1).model_dump(mode="json", by_alias=True)
    document["id"] = document.pop("key")
    document.update(overrides)
    return {k: v for k, v in document.items() if v is not None or k in overrides}


async def _terminal_row(provider: IGraphDBProvider, org: str, **overrides: Any) -> str:
    document = stage_document(org, **{"status": "COMPLETED", "attempt": 1, "followersDue": True, **overrides})
    assert await provider.stage_state_create(document)
    return document["id"]


async def test_stage_state_stores_the_follower_fields_under_its_schema(world) -> None:
    provider, run = world
    key = await _terminal_row(provider, f"org-fields-{run}", superseded=True, followersAfterKey="k1")

    stored = await provider.stage_state_get(key)

    assert stored is not None
    assert stored["superseded"] is True and stored["followersDue"] is True and stored["followersAfterKey"] == "k1"


async def test_the_followers_cas_is_fenced_on_the_attempt_and_the_after_key_the_page_read(world) -> None:
    provider, run = world
    key = await _terminal_row(provider, f"org-cas-{run}", followersAfterKey=None)

    assert not await provider.stage_state_followers_cas(
        key, expected_attempt=2, expected_after_key=None, after_key="a", clear_due=False
    ), "a continuation of another attempt is a no-op"
    assert await provider.stage_state_followers_cas(
        key, expected_attempt=1, expected_after_key=None, after_key="a", clear_due=False
    )
    assert not await provider.stage_state_followers_cas(
        key, expected_attempt=1, expected_after_key=None, after_key="b", clear_due=False
    ), "a page that read the row before the write cannot write"
    stored = await provider.stage_state_get(key)
    assert stored is not None and stored["followersAfterKey"] == "a" and stored["followersDue"] is True


async def test_two_chains_of_one_terminal_state_do_not_clear_each_others_flag_on_the_wrong_progress(world) -> None:
    """the fence is ``(attempt, followersAfterKey read)``, not ``updatedAt``, so a page write by one chain
    does not fail the other chain's clear when it read the same progress, and does when it read a stale one."""
    provider, run = world
    key = await _terminal_row(provider, f"org-chains-{run}", followersAfterKey=None)
    # Chain B read progress None, chain A then wrote page 1.
    assert await provider.stage_state_followers_cas(
        key, expected_attempt=1, expected_after_key=None, after_key="k1", clear_due=False
    )

    assert not await provider.stage_state_followers_cas(
        key, expected_attempt=1, expected_after_key=None, after_key=None, clear_due=True
    ), "chain B's end-of-chain clear read stale progress: the flag stays for the sweep"
    assert (await provider.stage_state_get(key))["followersDue"] is True  # type: ignore[index]
    assert await provider.stage_state_followers_cas(
        key, expected_attempt=1, expected_after_key="k1", after_key=None, clear_due=True
    )
    stored = await provider.stage_state_get(key)
    assert stored is not None
    assert _present(stored, "followersDue", "followersAfterKey") == [], "cleared fields are absent"


async def test_a_later_terminal_attempt_keeps_its_own_flag(world) -> None:
    provider, run = world
    key = await _terminal_row(provider, f"org-attempt-{run}")
    assert await provider.stage_state_compare_and_set(
        key, "COMPLETED", "COMPLETED", {"attempt": 2, "followersDue": True, "followersAfterKey": None, "updatedAtMs": 9}
    )

    assert not await provider.stage_state_followers_cas(
        key, expected_attempt=1, expected_after_key=None, after_key=None, clear_due=True
    )
    stored = await provider.stage_state_get(key)
    assert stored is not None and stored["followersDue"] is True and stored["attempt"] == 2


async def test_followers_due_lists_standing_flags_older_than_the_threshold_oldest_first(world) -> None:
    provider, run = world
    old = await _terminal_row(provider, f"org-due-a-{run}", updatedAtMs=10)
    newer = await _terminal_row(provider, f"org-due-b-{run}", updatedAtMs=20)
    await _terminal_row(provider, f"org-due-c-{run}", updatedAtMs=30)
    await _terminal_row(provider, f"org-due-d-{run}", updatedAtMs=5, followersDue=None)

    rows = await provider.stage_states_followers_due(25, 100)

    mine = [r["id"] for r in rows if r["id"] in {old, newer}]
    assert mine == [old, newer]
    assert all(r["updatedAtMs"] < 25 and r["followersDue"] is True for r in rows)


# ---- the flag fence ----------------------------------------------------------------------------------------


async def test_the_reconcile_flag_clear_acts_only_on_the_token_it_read(world) -> None:
    provider, run = world
    org = f"org-token-{run}"
    await _put(provider, _record(f"twin-{run}", org, duplicateReconcilePending=True, duplicateReconcileToken=2))

    assert not await provider.update_node_fields_if_match(
        f"twin-{run}", RECORDS, {"duplicateReconcilePending": False}, {"duplicateReconcileToken": 1}
    )
    assert (await _get(provider, f"twin-{run}"))["duplicateReconcilePending"] is True
    assert await provider.update_node_fields_if_match(
        f"twin-{run}", RECORDS, {"duplicateReconcilePending": False}, {"duplicateReconcileToken": 2}
    )
    assert (await _get(provider, f"twin-{run}"))["duplicateReconcilePending"] is False


# ---- bookkeeping failure -----------------------------------------------------------------------------------


async def test_a_failed_bookkeeping_write_promotes_nothing_and_answers_minus_one(world, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, run = world
    org = f"org-bookkeeping-{run}"
    await _put(
        provider,
        _record(f"twin-{run}", org, indexingStatus="COMPLETED", extractionStatus="QUEUED", virtualRecordId=f"vr-{org}"),
        _record(f"copy-{run}", org, indexingStatus="QUEUED"),
    )

    async def refuse(*_args: object, **_kwargs: object) -> bool:
        return False

    monkeypatch.setattr(provider, "batch_update_nodes", refuse)

    assert await provider.update_queued_duplicates_status(f"twin-{run}", "COMPLETED", f"vr-{org}", run_md5=f"md5-{org}") == -1

    copy = await _get(provider, f"copy-{run}")
    assert copy["indexingStatus"] == "QUEUED" and _present(copy, CLASSIFY_OWED) == []


# ---- index use ---------------------------------------------------------------------------------------------

_SEEDED = 3000


async def _plan(provider: IGraphDBProvider, field: str) -> tuple[set[str], str]:
    """The operators and the index details of the due-time page query on this store."""
    if isinstance(provider, Neo4jProvider):
        from app.services.graph_db.neo4j.neo4j_provider import _owed_due_cypher

        query = "EXPLAIN " + _owed_due_cypher("Record", field)
        params = {"org": "o", "due": 5, "after_due": -1, "after_id": "", "limit": 500}
        async with provider.client.driver.session(database=provider.client.database) as session:
            summary = await (await session.run(query, params)).consume()
        found: set[str] = set()
        details: list[str] = []

        def walk(plan: dict) -> None:
            kind = (plan.get("operatorType") or plan["operator_type"]).split("@")[0]
            found.add(kind)
            if "Index" in kind:
                details.append(str(plan.get("args", {}).get("Details", "")))
            for child in plan.get("children", []):
                walk(child)

        walk(summary.plan)
        return found, " ".join(details)
    assert isinstance(provider, ArangoHTTPProvider)
    from app.services.graph_db.arango.arango_http_provider import _owed_due_aql

    client = provider.http_client
    session = await client._get_session()
    bind = {"@collection": RECORDS, "org": "o", "due": 5, "after_due": -1, "after_key": "", "limit": 500}
    async with session.post(
        f"{client.base_url}/_db/{client.database}/_api/explain", json={"query": _owed_due_aql(field), "bindVars": bind}
    ) as resp:
        plan = await resp.json()
    nodes = plan["plan"]["nodes"]
    return {n["type"] for n in nodes}, " ".join(str(i["fields"]) for n in nodes for i in n.get("indexes", []))


@pytest.mark.parametrize("field", [CLASSIFY_DUE, ENTITIES_DUE])
async def test_the_due_page_query_seeks_its_index_and_scans_nothing(world, field: str) -> None:
    provider, run = world
    org = f"org-plan-{run}"
    for start in range(0, _SEEDED, 500):
        await _put(provider, *(
            _record(f"s{i}-{run}", org, indexingStatus="COMPLETED", contentRev=REV, virtualRecordId=f"vr-{i % 50}-{run}",
                    **({CLASSIFY_DUE: 10_000 + i, ENTITIES_DUE: 10_000 + i} if i % 20 == 0 else {}))
            for i in range(start, start + 500)
        ))
    operators, indexes = await _plan(provider, field)

    assert not operators & {"NodeByLabelScan", "AllNodesScan", "EnumerateCollectionNode"}, operators
    assert operators & {"NodeIndexSeek", "IndexNode"}, (operators, indexes)
    assert field in indexes, (operators, indexes)


# ---- a revision the stage runtime never recorded ------------------------------------------------


class _NoStageRuntimeState:
    """What the stage-state store and the coordinator answer for content indexed before the stage runtime existed."""

    async def get(self, key: str) -> None:
        return None

    async def get_many(self, vrid: str, rev: str) -> dict:
        return {}

    async def has_seen_revision(self, vrid: str, rev: str) -> bool:
        return False

    async def redrive_for_followers(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("nothing is recorded for the revision: there is nothing to redrive")


async def _legacy_sweep(provider: IGraphDBProvider, org: str, passes: int = 3) -> list[int]:
    none = _NoStageRuntimeState()
    clock = [int(time.time() * 1000)]
    enrichment = FollowerEnrichment(provider, none, lambda _job: None, logger=logger, clock_ms=lambda: clock[0])  # type: ignore[arg-type]
    sweep = FollowerSweep(provider, none, enrichment, none, RepresentativePicker(), logger=logger, clock_ms=lambda: clock[0])  # type: ignore[arg-type]
    visits = []
    for _ in range(passes):
        clock[0] += DUPLICATE_RECONCILE_GRACE_MS + 1
        with for_org(org, job="dup-legacy-sweep"):
            visits.append(await sweep.run_org(org))
    return visits


@pytest.mark.parametrize("rev", [REV, None], ids=["twin-has-rev", "twin-no-rev"])
async def test_copies_of_a_revision_the_runtime_never_recorded_end_final_with_no_marker_left(world, rev: str | None) -> None:
    """Content indexed before the stage runtime: the copy takes its twin's outcome and its markers go, so the sweep
    reads it once, whether or not the twin has a revision (a copy with no ``contentRev`` is fenced on ``""``)."""
    provider, run = world
    org = f"org-legacy-{run}"
    twin = {"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5, "virtualRecordId": f"vr-{org}"}
    if rev:
        twin["contentRev"] = rev
    await _put(provider, _record(f"twin-{run}", org, **twin))
    for i in range(3):
        await _owed_copy(provider, f"copy{i}-{run}", org, contentRev=rev, virtualRecordId=f"vr-{org}")

    visits = await _legacy_sweep(provider, org)

    assert visits == [6, 0, 0], "each marked copy is read once"
    for i in range(3):
        copy = await _get(provider, f"copy{i}-{run}")
        assert copy["extractionStatus"] == "COMPLETED"
        assert _present(copy, CLASSIFY_OWED, CLASSIFY_DUE, ENTITIES_OWED, ENTITIES_DUE) == []


async def test_a_legacy_copy_with_no_live_final_twin_ends_final_and_unowed(world) -> None:
    provider, run = world
    org = f"org-legacy-lone-{run}"
    await _owed_copy(provider, f"copy-{run}", org, virtualRecordId=f"vr-{org}")

    assert await _legacy_sweep(provider, org) == [2, 0, 0]

    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == "SKIPPED"
    assert _present(copy, CLASSIFY_OWED, CLASSIFY_DUE, ENTITIES_OWED, ENTITIES_DUE) == []


async def test_the_owed_copy_writes_do_not_cross_orgs(world) -> None:
    """the three owed-copy writes act only on a record of the org they run for (PostgreSQL already did)."""
    provider, run = world
    await _owed_copy(provider, f"copy-{run}", f"org-a-{run}", contentRev=None)
    with for_org(f"org-b-{run}", job="dup-test"):
        assert not await provider.settle_owed_copy(f"copy-{run}", "", "classify", {"extractionStatus": "COMPLETED"})
        assert not await provider.set_owed_due_time(f"copy-{run}", "", "classify", 5)
        assert not await provider.remove_orphan_owed_markers(f"copy-{run}", "other")
    copy = await _get(provider, f"copy-{run}")
    assert copy[CLASSIFY_OWED] is True and copy[CLASSIFY_DUE] != 5
    with for_org(f"org-a-{run}", job="dup-test"):
        assert await provider.settle_owed_copy(f"copy-{run}", "", "classify", {"extractionStatus": "COMPLETED"})


# ---- keep-old-copy and parser-identity writes meet a copy that owes enrichment ---------------------------


async def test_a_keep_old_copy_repoint_moves_an_owing_copy_and_keeps_its_markers_and_revision(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """``SwapCommitter._repoint_twins`` moves a twin that holds the old copy to the new one with one conditional write
    (vrid and identity only). A copy promoted early, still owing, keeps its markers and its revision; the settle then finds it
    under the new vrid by ``(vrid, rev)``. A twin that moved on meanwhile is not moved."""
    from app.services.graph_db.common.record_visibility import PENDING_VIRTUAL_RECORD_ID
    from app.services.graph_db.conditions import EQ, IS_NULL, Cond

    provider, run = world
    org = f"org-repoint-{run}"
    old, new = f"vr-old-{run}", f"vr-new-{run}"
    await _owed_copy(provider, f"copy-{run}", org, virtualRecordId=old)
    await _owed_copy(provider, f"moved-{run}", org, virtualRecordId=f"vr-other-{run}")

    def conditions(vrid: str) -> list[Cond]:
        return [Cond("virtualRecordId", EQ, vrid), Cond("md5Checksum", EQ, "md5-" + org),
                Cond("indexingStatus", EQ, "COMPLETED"), Cond(PENDING_VIRTUAL_RECORD_ID, IS_NULL)]

    with for_org(org, job="dup-test"):
        assert await provider.update_node_fields_if(f"copy-{run}", RECORDS, {"virtualRecordId": new}, conditions(old))
        assert not await provider.update_node_fields_if(f"moved-{run}", RECORDS, {"virtualRecordId": new}, conditions(old)), (
            "a twin that no longer names the old copy keeps what it has"
        )
        copy = await _get(provider, f"copy-{run}")
        assert copy["virtualRecordId"] == new and copy["contentRev"] == REV
        assert copy[CLASSIFY_OWED] is True and copy[ENTITIES_OWED] is True and copy[CLASSIFY_DUE] and copy[ENTITIES_DUE]
        rows = await provider.owed_copies_for_revision(org, new, REV, "classify", "", 10)
        assert [r.get("id") or r.get("_key") for r in rows] == [f"copy-{run}"], "found under the new vrid by (vrid, rev)"
        assert await provider.owed_copies_for_revision(org, old, REV, "classify", "", 10) == []
        assert await _bound(provider).settle_owed_copy(f"copy-{run}", REV, "classify", {"extractionStatus": "COMPLETED"})


async def test_parser_identity_adoption_leaves_the_markers_and_is_fenced_on_the_revision(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """``EventProcessor._adopt_parser_identity`` labels an unlabelled copy with one write fenced on its revision, index time
    and vrid. On a copy that owes enrichment it adds only the identity fields; on a copy whose revision moved it writes nothing."""
    from app.modules.pipeline import parser_identity
    from app.services.graph_db.conditions import EQ, IS_NULL, Cond

    monkeypatch.setenv("RECORD_PARSER_IDENTITY_WRITE", "true")
    provider, run = world
    org = f"org-identity-{run}"
    vrid = f"vr-{org}"
    await _owed_copy(provider, f"copy-{run}", org, lastIndexTimestamp=1000)
    await _owed_copy(provider, f"moved-{run}", org, lastIndexTimestamp=1000, contentRev="rev-2")
    fields = parser_identity.indexed_parser_fields("inproc:txt@1", parser_identity.SOURCE_ADOPTED, at=1000, vrid=vrid)
    assert fields, "the identity write is enabled for this test"

    def conditions(rev: str) -> list[Cond]:
        return [Cond("contentRev", EQ, rev), Cond("lastIndexTimestamp", EQ, 1000), Cond("virtualRecordId", EQ, vrid),
                Cond(parser_identity.IDENTITY_FIELD, IS_NULL)]

    with for_org(org, job="dup-test"):
        assert await provider.update_node_fields_if(f"copy-{run}", RECORDS, fields, conditions(REV))
        assert not await provider.update_node_fields_if(f"moved-{run}", RECORDS, fields, conditions(REV)), "moved to another revision"
        assert not await provider.update_node_fields_if(f"copy-{run}", RECORDS, fields, conditions(REV)), "adopted once"
    copy = await _get(provider, f"copy-{run}")
    assert copy[parser_identity.IDENTITY_FIELD] == "inproc:txt@1"
    assert copy[CLASSIFY_OWED] is True and copy[ENTITIES_OWED] is True and copy["contentRev"] == REV and copy["extractionStatus"] == "NOT_STARTED"
    assert _present(await _get(provider, f"moved-{run}"), parser_identity.IDENTITY_FIELD) == []


# ---- the legacy path's guards -------------------------------------------------------------------


class _LegacyRig:
    """The real sweep, handler and enrichment over the store, with no stage state recorded for any revision."""

    def __init__(self, provider: IGraphDBProvider, org: str, sync_entities: Any = None) -> None:
        from unittest.mock import MagicMock

        from app.modules.pipeline.followers import FollowerJobHandler

        self.org, self.provider = org, provider
        self.none = _NoStageRuntimeState()
        self.clock = [int(time.time() * 1000)]
        self.enrichment = FollowerEnrichment(
            provider, self.none, lambda _job: None, logger=logger, clock_ms=lambda: self.clock[0], sync_entities=sync_entities,  # type: ignore[arg-type]
        )
        self.sweep = FollowerSweep(provider, self.none, self.enrichment, self.none, RepresentativePicker(), logger=logger, clock_ms=lambda: self.clock[0])  # type: ignore[arg-type]
        self.handler = FollowerJobHandler(provider, self.none, self.enrichment, MagicMock(), self.none, RepresentativePicker(), logger=logger)  # type: ignore[arg-type]

    async def sweep_pass(self) -> int:
        """The next pass that finds due every copy the last one deferred: at least a grace period later, and no earlier than their due times (a
        copy that could not be settled waits as long as it has owed, at most OWED_RETRY_CAP_MS)."""
        from app.modules.pipeline.followers import OWED_RETRY_CAP_MS

        with for_org(self.org, job="dup-legacy-rig"):
            horizon = self.clock[0] + OWED_RETRY_CAP_MS + DUPLICATE_RECONCILE_GRACE_MS
            dues = [row[due] for stage, (_marker, due) in OWED_FIELDS.items() for row in await self.provider.owed_copies_due(self.org, stage, horizon, None, 1000)]
            self.clock[0] = max(self.clock[0] + DUPLICATE_RECONCILE_GRACE_MS + 1, max(dues, default=0))
            return await self.sweep.run_org(self.org)


async def _twin(provider: IGraphDBProvider, key: str, org: str, **fields: Any) -> None:
    row = {"indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "virtualRecordId": f"vr-{org}", "contentRev": REV, **fields}
    if row["extractionStatus"] == "COMPLETED" and "lastExtractionTimestamp" not in fields:
        row["lastExtractionTimestamp"] = 5  # a real classification stamps it, and a legacy source must carry the stamp
    await _put(provider, _record(key, org, **{k: v for k, v in row.items() if v is not None}))


async def test_a_copy_beside_a_twin_whose_handoff_is_pending_is_deferred_not_skipped(world) -> None:
    """the twin is indexed, extraction QUEUED, no stage state yet (between its indexed write and the hand-off). The copy
    stays owed with a later due time; when the twin's enrichment ends the copy takes its outcome."""
    provider, run = world
    org = f"org-pending-{run}"
    await _twin(provider, f"twin-{run}", org, extractionStatus="QUEUED")
    for i in range(3):
        await _owed_copy(provider, f"copy{i}-{run}", org)
    rig = _LegacyRig(provider, org)

    assert await rig.sweep_pass() == 6
    for i in range(3):
        copy = await _get(provider, f"copy{i}-{run}")
        assert copy["extractionStatus"] == "NOT_STARTED" and "reason" not in copy, "not finalised while the twin's enrichment is pending"
        assert copy[CLASSIFY_OWED] is True and copy[ENTITIES_OWED] is True
        assert copy[CLASSIFY_DUE] > rig.clock[0], "read again one grace period later, not every pass"
    assert await rig.sweep_pass() == 6, "the next pass, past the new due time, reads them again"
    assert (await _get(provider, f"copy0-{run}"))["extractionStatus"] == "NOT_STARTED"

    with for_org(org, job="dup-test"):
        assert await provider.update_node(f"twin-{run}", RECORDS, {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5})
    assert await rig.sweep_pass() == 6
    for i in range(3):
        copy = await _get(provider, f"copy{i}-{run}")
        assert copy["extractionStatus"] == "COMPLETED"
        assert _present(copy, CLASSIFY_OWED, CLASSIFY_DUE, ENTITIES_OWED, ENTITIES_DUE) == []


async def test_a_deferred_twin_also_means_pending(world) -> None:
    provider, run = world
    org = f"org-deferred-{run}"
    await _twin(provider, f"twin-{run}", org, extractionStatus="NOT_STARTED", extractionDeferred=True)
    await _owed_copy(provider, f"copy-{run}", org)
    rig = _LegacyRig(provider, org)
    await rig.sweep_pass()
    assert (await _get(provider, f"copy-{run}"))["extractionStatus"] == "NOT_STARTED"


@pytest.mark.parametrize(
    "twin_fields",
    [
        {"orgId": "other-org"},  # a vrid is not org-scoped: another organisation's record is never a source
        {"contentRev": "rev-other"},  # another revision of the content
        {"extractionStatus": "SKIPPED", "reason": "no_enrichment_source"},  # a copy finalised for want of a source is not one
        {"classifyOwed": True, "classifyOwedDueAt": 4_000_000_000_000},  # a sibling that still owes is a copy, not a source
        {"indexingStatus": "FAILED"},  # a sibling that ended without being indexed can produce nothing
        {"indexingStatus": "AUTO_INDEX_OFF"},  # parked by the connector's indexing filters (no reason): it is not coming back
    ],
    ids=["other-org", "other-rev", "no-source-copy", "owing-sibling", "failed", "filter-parked"],
)
async def test_a_sibling_that_is_not_a_source_lends_nothing(world, twin_fields: dict[str, Any]) -> None:
    provider, run = world
    org = f"org-nosrc-{run}"
    await _twin(provider, f"twin-{run}", org, **twin_fields)
    await _owed_copy(provider, f"copy-{run}", org)
    rig = _LegacyRig(provider, org)

    await rig.sweep_pass()

    copy = await _get(provider, f"copy-{run}")
    assert (copy["extractionStatus"], copy.get("reason")) == ("SKIPPED", "no_enrichment_source")
    assert _present(copy, CLASSIFY_OWED, ENTITIES_OWED) == []


async def test_a_failed_entity_sync_keeps_the_legacy_copy_owed_until_it_succeeds(world) -> None:
    from unittest.mock import AsyncMock

    provider, run = world
    org = f"org-sync-{run}"
    await _twin(provider, f"twin-{run}", org)
    await _owed_copy(provider, f"copy-{run}", org)
    sync = AsyncMock(return_value=False)
    rig = _LegacyRig(provider, org, sync_entities=sync)

    await rig.sweep_pass()
    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == "COMPLETED" and _present(copy, CLASSIFY_OWED) == [], "the classification settled"
    assert copy[ENTITIES_OWED] is True, "the entities stay owed while their entity sync fails"
    sync.return_value = True
    await rig.sweep_pass()
    assert _present(await _get(provider, f"copy-{run}"), ENTITIES_OWED, ENTITIES_DUE) == []


async def test_the_follower_handler_and_the_inline_settle_take_the_legacy_path_too(world) -> None:
    from app.modules.pipeline.models import FollowerJob

    provider, run = world
    org = f"org-paths-{run}"
    await _twin(provider, f"twin-{run}", org)
    for key in ("handler", "inline"):
        await _owed_copy(provider, f"{key}-{run}", org)
    rig = _LegacyRig(provider, org)
    with for_org(org, job="dup-legacy-rig"):
        # The inline path: the attach's own settle of one copy right after its COMPLETED write.
        assert (await rig.sweep.settle_copy(f"inline-{run}", "classify")).value == "settled"
        assert (await _get(provider, f"handler-{run}"))[CLASSIFY_OWED] is True, "the inline settle took only its own copy"
        # The handler path: a fast-path follower job for a revision with no recorded state settles the others.
        await rig.handler.handle(FollowerJob(org_id=org, virtual_record_id=f"vr-{org}", rev=REV, stage="classify", row=False))
    for key in ("handler", "inline"):
        copy = await _get(provider, f"{key}-{run}")
        assert copy["extractionStatus"] == "COMPLETED" and _present(copy, CLASSIFY_OWED) == [], key


async def test_a_due_time_is_set_on_a_copy_with_no_revision_by_the_empty_revision(world) -> None:
    """The deferral path of a copy with no ``contentRev``: ``""`` matches a missing revision in the due-time write too."""
    provider, run = world
    org = f"org-norev-{run}"
    await _owed_copy(provider, f"copy-{run}", org, contentRev=None)
    assert await _bound(provider).set_owed_due_time(f"copy-{run}", "", "classify", 12345)
    assert (await _get(provider, f"copy-{run}"))[CLASSIFY_DUE] == 12345


async def test_the_real_twin_repoint_keeps_an_owing_copys_markers_and_revision(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """``SwapCommitter._repoint_twins`` itself (not a restatement of its conditions) moves the twin that holds the
    old copy to the new one; an owing copy among them keeps its markers and revision and is found under the new vrid."""
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.indexing import keep_old_copy
    from app.modules.transformers.swap_commit import SwapCommitter

    provider, run = world
    org = f"org-realrepoint-{run}"
    old, new = f"vr-old-{run}", f"vr-new-{run}"
    await _put_apps(provider, f"conn-{org}", org, active=True)  # a write into the records of a connector needs its document
    # The committer already names the new copy; the owing copy and an unrelated twin still name the old one.
    await _put(provider, _record(f"committer-{run}", org, indexingStatus="COMPLETED", virtualRecordId=new, extractionStatus="COMPLETED"))
    await _owed_copy(provider, f"copy-{run}", org, virtualRecordId=old, lastIndexTimestamp=1000)
    await _put(provider, _record(f"other-{run}", org, indexingStatus="COMPLETED", virtualRecordId=old, md5Checksum="md5-different"))
    monkeypatch.setattr("app.modules.transformers.swap_commit.sync_vector_membership", AsyncMock())
    monkeypatch.setattr("app.modules.transformers.swap_commit.notify_record_vrid_moved", AsyncMock())
    orchestrator = MagicMock()
    orchestrator.graph_provider = provider
    orchestrator.vector_store.collection_registry.resolve_write_collection.return_value = "records"
    orchestrator.blob_storage.get_record_from_storage = AsyncMock(return_value={"md5_hash": "md5-" + org})
    ctx = MagicMock()
    ctx.record.id = f"committer-{run}"
    swap = keep_old_copy.SwapRun(record_id=f"committer-{run}", org_id=org, old_vrid=old, new_vrid=new)

    with for_org(org, job="dup-test"):
        await SwapCommitter(orchestrator)._repoint_twins(ctx, swap)
        rows = await provider.owed_copies_for_revision(org, new, REV, "classify", "", 10)

    copy = await _get(provider, f"copy-{run}")
    assert copy["virtualRecordId"] == new and copy["contentRev"] == REV
    assert copy[CLASSIFY_OWED] is True and copy[ENTITIES_OWED] is True
    assert [r.get("id") or r.get("_key") for r in rows] == [f"copy-{run}"]
    assert (await _get(provider, f"other-{run}"))["virtualRecordId"] == old, "a record with other bytes stays on the old copy"


@pytest.mark.parametrize(
    "twin_fields",
    [
        {"indexingStatus": "IN_PROGRESS"},  # the twin runs again on the same revision
        {"indexingStatus": "QUEUED"},  # a transient failure requeued it
        {"extractionStatus": "IN_PROGRESS", "processingStartedAt": int(time.time() * 1000)},  # a run within stale recovery's window
        {"extractionStatus": "PAUSED"},
        {"indexingStatus": "AUTO_INDEX_OFF", "reason": CONNECTOR_OFF},  # parked by a connector turned off meanwhile
    ],
    ids=["indexing-in-progress", "indexing-queued", "extraction-in-progress", "extraction-paused", "connector-turned-off"],
)
async def test_every_state_in_which_a_sibling_can_still_produce_an_outcome_is_pending(world, twin_fields: dict[str, Any]) -> None:
    provider, run = world
    org = f"org-pend-{run}"
    await _twin(provider, f"twin-{run}", org, **{"extractionStatus": "QUEUED", **twin_fields})
    await _owed_copy(provider, f"copy-{run}", org)
    rig = _LegacyRig(provider, org)

    await rig.sweep_pass()

    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == "NOT_STARTED" and "reason" not in copy and copy[CLASSIFY_OWED] is True
    assert copy[CLASSIFY_DUE] > rig.clock[0]


async def test_the_pending_deferral_never_overwrites_a_due_time_written_after_it_was_read(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """between the settle's read of the copy and its deferral, a follower gives the copy a new due time; the
    deferral is fenced on the value it read, so the newer one stands."""
    provider, run = world
    org = f"org-race-{run}"
    await _twin(provider, f"twin-{run}", org, extractionStatus="QUEUED")
    await _owed_copy(provider, f"copy-{run}", org)
    rig = _LegacyRig(provider, org)
    newer = int(time.time() * 1000) + 777_000
    real = provider.get_document
    raced = []

    async def racing(key: str, *args: Any, **kwargs: Any) -> Any:
        found = await real(key, *args, **kwargs)
        if key == f"twin-{run}" and not raced:
            raced.append(key)  # the twin is read after the copy: the due time moves now
            with for_org(org, job="dup-race"):
                assert await _bound(provider).set_owed_due_time(f"copy-{run}", REV, "classify", newer)
        return found

    monkeypatch.setattr(provider, "get_document", racing)
    await rig.sweep_pass()

    assert raced
    assert (await _get(provider, f"copy-{run}"))[CLASSIFY_DUE] == newer


# ---- the stranded-record sweep recovers a lost hand-off at its root ---------------------------------------


class _SweepProducer:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_event(self, topic: str, event_type: str, payload: dict, key: str | None = None) -> bool:
        self.sent.append(str(key))
        return True


async def test_the_stranded_sweep_finds_the_lost_handoffs_of_indexed_records_by_keyset_on_every_store(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """The walk's two filters (QUEUED extraction; deferred to first use) and the keyset, on the real stores: a twin with no copies,
    a deferred twin and a QUEUED twin are sent once; a classified one, one on an inactive connector, one whose hand-off the runtime
    recorded and another organisation's are not. The copies of a recovered twin are never touched by the sweep."""
    import app.indexing_main as indexing_main
    from app.config.constants.arangodb import CollectionNames
    from app.indexing_main import _republish_stranded_records

    provider, run = world
    org = f"org-sweep-{run}"
    other = f"org-sweep-other-{run}"
    indexed_at = int(time.time() * 1000) - 7_200_000
    live, off = f"app-live-{run}", f"app-off-{run}"
    await _put_apps(provider, live, org, active=True)
    await _put_apps(provider, off, org, active=False)
    base = {"indexingStatus": "COMPLETED", "extractionStatus": "QUEUED", "lastIndexTimestamp": indexed_at, "contentRev": REV}

    async def twin(key: str, org_id: str = org, connector: str = live, **fields: Any) -> None:
        row = _record(f"{key}-{run}", org_id, **{**base, "virtualRecordId": f"vr-{key}-{run}", **fields})
        row["connectorId"] = connector
        await _put(provider, row)

    await twin("queued")
    await twin("deferred", extractionStatus="NOT_STARTED", extractionDeferred=True)
    await twin("classified", extractionStatus="COMPLETED")
    await twin("off", connector=off)
    await twin("recorded", contentRev="rev-recorded")
    await twin("foreign", org_id=other)
    await _owed_copy(provider, f"copy-{run}", org, virtualRecordId=f"vr-queued-{run}")
    producer = _SweepProducer()

    async def lost(record: Any) -> bool:
        return record.get("contentRev") != "rev-recorded" and record.get("extractionStatus") in ("QUEUED", "NOT_STARTED")

    async def run_coordination(coro: Any) -> Any:
        return await coro

    indexing_main._handoff_walks.clear()
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "3600")
    with for_org(org, job="dup-sweep"):
        sent = await _republish_stranded_records(
            graph_provider=provider, logger=logger, producer=producer, run_coordination=run_coordination,  # type: ignore[arg-type]
            concurrency_manager=None, page_size=2, org_id=org, handoff_lost=lost,
        )
        records = {k: await _get(provider, f"{k}-{run}") for k in ("queued", "deferred", "classified", "off", "recorded")}

    assert sorted(producer.sent) == sorted([f"queued-{run}", f"deferred-{run}"]) and sent >= 2
    assert records["queued"]["republishCount"] == 1 and records["deferred"]["republishCount"] == 1
    assert all("republishCount" not in records[k] for k in ("classified", "off", "recorded"))
    assert (await _get(provider, f"copy-{run}"))["extractionStatus"] == "NOT_STARTED", "the copies only wait"
    assert CollectionNames.RECORDS.value == RECORDS


async def _put_apps(provider: IGraphDBProvider, key: str, org: str, *, active: bool) -> None:
    await provider.batch_upsert_nodes(
        [{"id": key, "orgId": org, "name": "Drive", "type": "Drive", "appGroup": "Google Workspace", "scope": "team", "isActive": active,
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], CollectionNames.APPS.value,
    )


# ---- the extraction-waiting page: the lost-hand-off walk reads its own set -------------------------------------


async def _waiting_world(provider: IGraphDBProvider, run: str, org: str, others: int) -> None:
    base = {"indexingStatus": "COMPLETED", "contentRev": REV}
    for i in range(7):
        await _put(provider, _record(f"q{i}-{run}", org, **base, extractionStatus="QUEUED"))
        await _put(provider, _record(f"d{i}-{run}", org, **base, extractionStatus="NOT_STARTED", extractionDeferred=True))
    await _put(provider, _record(f"qx-{run}", org, indexingStatus="IN_PROGRESS", extractionStatus="QUEUED", contentRev=REV))
    await _put(provider, _record(f"dx-{run}", org, **base, extractionStatus="COMPLETED", extractionDeferred=True))  # a flag that no longer applies
    await _put(provider, _record(f"nx-{run}", org, **base, extractionStatus="NOT_STARTED"))
    await _put(provider, _record(f"fq-{run}", f"{org}-other", **base, extractionStatus="QUEUED"))
    for start in range(0, others, 500):
        await _put(provider, *(
            _record(f"o{i}-{run}", org, **base, extractionStatus="COMPLETED") for i in range(start, min(others, start + 500))
        ))


async def test_the_extraction_waiting_page_returns_exactly_its_set_in_key_order_by_keyset(world) -> None:
    provider, run = world
    org = f"org-waiting-{run}"
    await _waiting_world(provider, run, org, others=20)
    with for_org(org, job="dup-waiting"):
        for kind, prefix in (("queued", "q"), ("deferred", "d")):
            seen: list[str] = []
            after = None
            while True:
                page = await provider.get_extraction_waiting_page(org, kind, after, 3)
                seen += [r["_key"] for r in page]
                if len(page) < 3:
                    break
                after = page[-1]["_key"]
            assert seen == sorted(f"{prefix}{i}-{run}" for i in range(7)), (kind, seen)
        with pytest.raises(ValueError):
            await provider.get_extraction_waiting_page(org, "everything", None, 3)


async def _page_cost(provider: IGraphDBProvider, org: str, kind: str) -> tuple[int, set[str]]:
    """(db hits, operators) of one page of the set, on this store; Neo4j PROFILEs the page, ArangoDB reads its EXPLAIN."""
    if isinstance(provider, Neo4jProvider):
        from app.services.graph_db.neo4j.neo4j_provider import (
            extraction_waiting_page_query,
        )

        async with provider.client.driver.session(database=provider.client.database) as session:
            result = await session.run("PROFILE " + extraction_waiting_page_query(kind, "Record"), {"org": org, "after": "", "limit": 3})
            await result.consume()
            summary = await result.consume()
        ops: set[str] = set()

        def walk(plan: Any) -> int:
            ops.add((plan.get("operatorType") or plan["operator_type"]).split("@")[0])
            return int(plan["args"].get("db_hits", plan["args"].get("DbHits", 0))) + sum(walk(c) for c in plan.get("children", []))

        return walk(summary.profile), ops
    assert isinstance(provider, ArangoHTTPProvider)
    from app.services.graph_db.arango.arango_http_provider import (
        EXTRACTION_WAITING_INDEXES,
        _extraction_waiting_aql,
    )

    client = provider.http_client
    session = await client._get_session()
    bind = {"@collection": RECORDS, "org": org, "after": "", "limit": 3}
    async with session.post(
        f"{client.base_url}/_db/{client.database}/_api/explain", json={"query": _extraction_waiting_aql(kind), "bindVars": bind}
    ) as resp:
        plan = await resp.json()
    nodes = plan["plan"]["nodes"]
    names = " ".join(str(i["name"]) for n in nodes for i in n.get("indexes", []))
    assert EXTRACTION_WAITING_INDEXES[kind][0] in names, names
    return 0, {n["type"] for n in nodes}


@pytest.mark.parametrize("kind", ["queued", "deferred"])
async def test_a_page_of_the_extraction_waiting_set_costs_a_page_whatever_the_org_holds(world, kind: str) -> None:
    """The plan seeks the set's index and nothing else (no label or collection scan, no sort over the org), and on Neo4j the db hits
    of a page do not grow with the records around it."""
    provider, run = world
    org = f"org-waiting-cost-{run}"
    await _waiting_world(provider, run, org, others=300)
    small, ops = await _page_cost(provider, org, kind)
    assert not ops & {"NodeByLabelScan", "AllNodesScan", "EnumerateCollectionNode", "Sort", "SortNode"}, ops
    assert ops & {"NodeIndexSeek", "IndexNode"}, ops
    for start in range(300, 2300, 500):
        await _put(provider, *(
            _record(f"o{i}-{run}", org, indexingStatus="COMPLETED", contentRev=REV, extractionStatus="COMPLETED", extractionDeferred=True)  # finished, flag never cleared
            for i in range(start, start + 500)
        ))
    large, _ = await _page_cost(provider, org, kind)
    assert small > 0 or not isinstance(provider, Neo4jProvider), "the PROFILE reports db hits"
    assert large <= small * 1.2 + 10, (small, large)


# ---- the copy takes the revision's outcome, from a sibling of the same content, fenced on the revisions it read -------------------


async def _give_topic(provider: IGraphDBProvider, org: str, run: str, record_key: str, name: str = "topic") -> str:
    topic = f"{name}-{run}"
    await provider.create_taxonomy_node_if_absent(
        TOPICS, {"id": topic, "name": name, "normalizedName": name, "orgId": org, "createdAtTimestamp": 1},
    )
    assert await provider.batch_create_edges(
        [{"from_id": record_key, "from_collection": RECORDS, "to_id": topic, "to_collection": TOPICS, "createdAtTimestamp": 1}],
        collection=BELONGS_TO_TOPIC,
    )
    return topic


async def _topics_of(provider: IGraphDBProvider, key: str) -> list[str]:
    return sorted(link["entityId"] for link in await provider.get_record_taxonomy_links([key]))


async def test_a_twin_with_no_revision_is_the_source_of_a_copy_that_has_one(world) -> None:
    """The attach gives the copy the revision it downloaded; a twin indexed before revisions were recorded has none. Same virtual record and
    same org is the same content, so the copy takes the twin's outcome and its edges, not ``no_enrichment_source``."""
    provider, run = world
    org = f"org-norev-{run}"
    await _twin(provider, f"twin-{run}", org, contentRev=None)
    topic = await _give_topic(provider, org, run, f"twin-{run}")
    await _owed_copy(provider, f"copy-{run}", org)

    await _LegacyRig(provider, org).sweep_pass()

    copy = await _get(provider, f"copy-{run}")
    assert (copy["extractionStatus"], copy.get("reason")) == ("COMPLETED", None)
    assert _present(copy, CLASSIFY_OWED, CLASSIFY_DUE, ENTITIES_OWED, ENTITIES_DUE) == []
    assert await _topics_of(provider, f"copy-{run}") == [topic]


async def test_a_revisionless_sibling_is_not_taken_for_a_copy_of_another_org(world) -> None:
    provider, run = world
    org = f"org-norev-x-{run}"
    await _twin(provider, f"twin-{run}", org, contentRev=None, orgId=f"other-{run}")
    await _owed_copy(provider, f"copy-{run}", org)
    await _LegacyRig(provider, org).sweep_pass()
    assert (await _get(provider, f"copy-{run}"))["reason"] == "no_enrichment_source"


@pytest.mark.parametrize(
    ("status", "reason"), [("SKIPPED", "password_protected"), ("SKIPPED", None), ("FAILED", "parse_error")],
    ids=["skipped-with-reason", "skipped", "failed"],
)
async def test_a_siblings_final_outcome_without_enrichment_is_the_copys_outcome(world, status: str, reason: str | None) -> None:
    """A sibling of the same org and revision whose classification ended SKIPPED or FAILED has no edges to copy, but it did produce the
    revision's outcome; the copy takes it (not ``no_enrichment_source``). SKIPPED is final; FAILED keeps the classification marker
    without a due time, as the stage runtime settles a recorded FAILED state."""
    provider, run = world
    org = f"org-final-{run}"
    await _twin(provider, f"twin-{run}", org, extractionStatus=status, reason=reason)
    await _owed_copy(provider, f"copy-{run}", org)

    await _LegacyRig(provider, org).sweep_pass()

    copy = await _get(provider, f"copy-{run}")
    # a FAILED outcome shows the user-facing sentence, not the sibling's internal reason, as the twin's own record does
    assert (copy["extractionStatus"], copy.get("reason")) == (status, ENRICHMENT_FAILED if status == "FAILED" else reason)
    assert _present(copy, ENTITIES_OWED, ENTITIES_DUE) == []
    if status == "FAILED":
        assert copy[CLASSIFY_OWED] is True and _present(copy, CLASSIFY_DUE) == []
    else:
        assert _present(copy, CLASSIFY_OWED, CLASSIFY_DUE) == []


async def test_a_completed_sibling_outranks_a_final_one_and_a_pending_one_outranks_both(world) -> None:
    provider, run = world
    org = f"org-rank-{run}"
    await _twin(provider, f"a-failed-{run}", org, extractionStatus="FAILED", reason="parse_error")
    await _twin(provider, f"b-done-{run}", org)
    topic = await _give_topic(provider, org, run, f"b-done-{run}")
    await _owed_copy(provider, f"copy-{run}", org)
    await _LegacyRig(provider, org).sweep_pass()
    copy = await _get(provider, f"copy-{run}")
    assert copy["extractionStatus"] == "COMPLETED" and await _topics_of(provider, f"copy-{run}") == [topic]

    org2 = f"org-rank2-{run}"
    await _twin(provider, f"c-skipped-{run}", org2, extractionStatus="SKIPPED")
    await _twin(provider, f"d-queued-{run}", org2, extractionStatus="QUEUED")
    await _owed_copy(provider, f"copy2-{run}", org2)
    await _LegacyRig(provider, org2).sweep_pass()
    pending = await _get(provider, f"copy2-{run}")
    assert pending["extractionStatus"] == "NOT_STARTED" and pending[CLASSIFY_OWED] is True, "a sibling still to finish is waited for"


async def test_the_relationship_copy_runs_only_while_both_records_hold_the_revision_it_was_read_against(world) -> None:
    provider, run = world
    org = f"org-fence-{run}"
    await _twin(provider, f"twin-{run}", org)
    await _twin(provider, f"bare-{run}", org, contentRev=None)
    topic = await _give_topic(provider, org, run, f"twin-{run}")
    bare_topic = await _give_topic(provider, org, run, f"bare-{run}", name="other")
    for key, rev in (("ok", REV), ("moved", "rev-moved"), ("twin-moved", REV), ("bare", None), ("bare-vs-rev", None)):
        await _owed_copy(provider, f"{key}-copy-{run}", org, contentRev=rev)

    async def copy(source: str, target: str, target_rev: str, source_rev: str) -> bool:
        return await provider.copy_document_relationships(
            f"{source}-{run}", f"{target}-copy-{run}", fence=CopyFence(target_rev=target_rev, source_rev=source_rev)
        )

    async def refused(source: str, target: str, target_rev: str, source_rev: str) -> None:
        with pytest.raises(CopyFenceError):
            await copy(source, target, target_rev, source_rev)

    assert await copy("twin", "ok", REV, REV) is True
    await refused("twin", "moved", REV, REV)  # the copy is on another revision
    await refused("twin", "twin-moved", REV, "rev-older")  # the source is on another revision
    assert await copy("bare", "bare", "", "") is True, "no revision on either side is the empty revision"
    await refused("twin", "bare-vs-rev", REV, REV)  # a copy with no revision is not on the revision the settle read
    with pytest.raises(CopyFenceError):
        await provider.copy_document_relationships(f"twin-{run}", f"missing-{run}", fence=CopyFence(REV, REV))
    assert await _topics_of(provider, f"ok-copy-{run}") == [topic]
    assert await _topics_of(provider, f"bare-copy-{run}") == [bare_topic]
    for refused in ("moved", "twin-moved", "bare-vs-rev"):
        assert await _topics_of(provider, f"{refused}-copy-{run}") == [], f"{refused}: nothing written"


@pytest.mark.parametrize("who", ["twin", "copy"])
async def test_a_legacy_copy_whose_twin_or_own_revision_moves_while_it_settles_gets_nothing_and_stays_owed(
    world, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    """The source is chosen for the copy's revision; before the edges are copied the twin (or the copy) is indexed again onto another
    revision. The copy must not take the newer edges, and must not settle: it stays owed for a later pass."""
    provider, run = world
    org = f"org-race-{who}-{run}"
    twin, copy_key = f"twin-{run}", f"copy-{run}"
    await _twin(provider, twin, org)
    topic = await _give_topic(provider, org, run, twin)
    await _owed_copy(provider, copy_key, org)
    original = provider.get_document
    moved: list[str] = []

    async def racing(key: str, collection: str, *args: Any, **kwargs: Any) -> Any:
        found = await original(key, collection, *args, **kwargs)
        if key == twin and collection == RECORDS and not moved:
            moved.append(key)
            with for_org(org, job="dup-test"):
                assert await provider.update_node(twin if who == "twin" else copy_key, RECORDS, {"contentRev": "rev-moved"})
        return found

    monkeypatch.setattr(provider, "get_document", racing)
    await _LegacyRig(provider, org).sweep_pass()
    monkeypatch.undo()

    assert moved, "the race ran"
    copy = await _get(provider, copy_key)
    assert await _topics_of(provider, copy_key) == [], "none of the twin's edges were written"
    if who == "twin":
        assert copy["extractionStatus"] == "NOT_STARTED" and copy[CLASSIFY_OWED] is True, "the copy is not settled"
    assert topic not in await _topics_of(provider, copy_key)


# ---- two copies of one pair, and the copy's own next revision, inside a copy's window ----------------------------------------------


async def _move(provider: IGraphDBProvider, org: str, key: str, rev: str) -> bool:
    with for_org(org, job="dup-test"):
        return await provider.update_node(key, RECORDS, {"contentRev": rev})


def _topic_edge(copy_key: str, topic: str) -> dict[str, Any]:
    return {"from_id": copy_key, "from_collection": RECORDS, "to_id": topic, "to_collection": TOPICS, "createdAtTimestamp": 1}


def _after_the_locking_statement(provider: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch, between: Any) -> None:
    """Neo4j: run ``between`` once, right after the statement that locks both records and copies, while the copy's transaction is open."""
    real_query = provider.client.execute_query  # type: ignore[attr-defined]

    async def execute_query(query: str, *args: Any, **kwargs: Any) -> Any:
        rows = await real_query(query, *args, **kwargs)
        if "SET record.id = record.id" in query:
            await between()
        return rows

    monkeypatch.setattr(provider.client, "execute_query", execute_query)  # type: ignore[attr-defined]


async def _race_world(provider: IGraphDBProvider, run: str, label: str) -> tuple[str, str, str, str]:
    org = f"org-{label}-{run}"
    twin, copy = f"twin-{run}", f"copy-{run}"
    await _twin(provider, twin, org)
    topic = await _give_topic(provider, org, run, twin)
    await _owed_copy(provider, copy, org)
    return org, twin, copy, topic


async def test_a_copy_that_loses_a_race_leaves_the_edges_the_winning_copy_wrote(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """Copy B is between its read and its write when copy A runs the same copy to the end and the twin is then indexed again. B must not
    take back what A wrote and settled on. Neo4j: B's transaction holds both records' locks, so A and the re-index wait for its commit.
    ArangoDB: B creates only what is absent and removes only what it created, so A's edges stay."""
    provider, run = world
    org, twin, copy, topic = await _race_world(provider, run, "win")
    fence = CopyFence(REV, REV)
    real = provider.batch_create_edges
    once: list[int] = []
    waiting: list[asyncio.Task[Any]] = []
    neo4j = isinstance(provider, Neo4jProvider)

    async def between() -> None:
        if once:
            return
        once.append(1)
        if neo4j:
            waiting.append(asyncio.create_task(provider.copy_document_relationships(twin, copy, fence=fence)))
            waiting.append(asyncio.create_task(_move(provider, org, twin, "rev-2")))
            await asyncio.sleep(1.5)
            assert [t.done() for t in waiting] == [False, False], "a second copy and a re-index wait for the commit of the copy that holds the locks"
        else:
            assert await provider.copy_document_relationships(twin, copy, fence=fence) is True, "copy A wins"
            assert await _move(provider, org, twin, "rev-2"), "and the twin is indexed again"

    async def batch_create_edges(edges: Any, collection: str, *args: Any, **kwargs: Any) -> Any:
        await between()
        return await real(edges, collection, *args, **kwargs)

    monkeypatch.setattr(provider, "batch_create_edges", batch_create_edges)
    if neo4j:
        _after_the_locking_statement(provider, monkeypatch, between)
    if not neo4j:
        real_aql = provider.http_client.execute_aql  # type: ignore[attr-defined]

        async def execute_aql(query: str, *args: Any, **kwargs: Any) -> Any:
            if "UPSERT" in query and "UPDATE {}" in query:
                await between()
            return await real_aql(query, *args, **kwargs)

        monkeypatch.setattr(provider.http_client, "execute_aql", execute_aql)  # type: ignore[attr-defined]
        with pytest.raises(CopyFenceError):
            await provider.copy_document_relationships(twin, copy, fence=fence)
    else:
        assert await provider.copy_document_relationships(twin, copy, fence=fence) is True
        results = await asyncio.gather(*waiting, return_exceptions=True)
        assert all(r is True or isinstance(r, CopyFenceError) for r in results), results

    assert await _topics_of(provider, copy) == [topic], "the copy keeps the edge that was written for the revision it settled on"


async def test_a_copy_that_loses_a_race_leaves_the_edge_the_copys_own_next_revision_wrote(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy is indexed again onto rev-2 and its own classification writes the same topic edge while a stale copy is between its read
    and its write: the stale copy never takes that edge back."""
    provider, run = world
    org, twin, copy, topic = await _race_world(provider, run, "own")
    fence = CopyFence(REV, REV)
    real = provider.batch_create_edges
    once: list[int] = []
    waiting: list[asyncio.Task[Any]] = []
    neo4j = isinstance(provider, Neo4jProvider)

    async def next_revision() -> None:
        assert await _move(provider, org, copy, "rev-2")
        with for_org(org, job="dup-test"):
            assert await real([_topic_edge(copy, topic)], BELONGS_TO_TOPIC)

    async def between() -> None:
        if once:
            return
        once.append(1)
        if neo4j:
            waiting.append(asyncio.create_task(next_revision()))
            await asyncio.sleep(1.5)
            assert not waiting[0].done(), "the copy's own re-index waits for the commit of the copy that holds its lock"
        else:
            await next_revision()

    async def batch_create_edges(edges: Any, collection: str, *args: Any, **kwargs: Any) -> Any:
        await between()
        return await real(edges, collection, *args, **kwargs)

    monkeypatch.setattr(provider, "batch_create_edges", batch_create_edges)
    if neo4j:
        _after_the_locking_statement(provider, monkeypatch, between)
        assert await provider.copy_document_relationships(twin, copy, fence=fence) is True
        await asyncio.gather(*waiting)
    else:
        real_aql = provider.http_client.execute_aql  # type: ignore[attr-defined]

        async def execute_aql(query: str, *args: Any, **kwargs: Any) -> Any:
            if "UPSERT" in query and "UPDATE {}" in query:
                await between()
            return await real_aql(query, *args, **kwargs)

        monkeypatch.setattr(provider.http_client, "execute_aql", execute_aql)  # type: ignore[attr-defined]
        with pytest.raises(CopyFenceError):
            await provider.copy_document_relationships(twin, copy, fence=fence)

    assert await _topics_of(provider, copy) == [topic], "the edge of the copy's own next revision stays"
    assert (await _get(provider, copy))["contentRev"] == "rev-2"


async def test_without_explicit_transactions_the_relationship_copy_still_checks_and_writes_in_one_statement(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """``NEO4J_CREATE_TRANSACTIONS`` off: the twin is indexed again onto rev-2, and its classification replaces its edges, just before the
    copy's statement runs. The statement checks the revisions it writes under, so the copy (still rev-1) gets nothing of rev-2."""
    from app.models.blocks import SemanticMetadata
    from app.modules.transformers.graphdb import GraphDBTransformer

    provider, run = world
    if not isinstance(provider, Neo4jProvider):
        return  # ArangoDB has no such setting: its copy is covered by the tests around this one
    org, twin, copy, topic = await _race_world(provider, run, "notx")
    newer = f"newer-{run}"
    with for_org(org, job="dup-test"):
        await provider.create_taxonomy_node_if_absent(TOPICS, {"id": newer, "name": "newer", "normalizedName": "newer", "orgId": org, "createdAtTimestamp": 1})
    monkeypatch.setattr(provider, "opens_explicit_transaction", lambda *_a, **_k: False)
    real_query = provider.client.execute_query  # type: ignore[attr-defined]
    moved: list[int] = []

    async def execute_query(query: str, *args: Any, **kwargs: Any) -> Any:
        if "SET record.id = record.id" in query and "BELONGS_TO_TOPIC" in query and not moved:  # the statement of the topic edges
            moved.append(1)
            assert await _move(provider, org, twin, "rev-2")
            with for_org(org, job="dup-test"):
                await GraphDBTransformer(provider, logger).write_taxonomy(twin, SemanticMetadata(topics=["newer"]))
        return await real_query(query, *args, **kwargs)

    monkeypatch.setattr(provider.client, "execute_query", execute_query)  # type: ignore[attr-defined]
    with pytest.raises(CopyFenceError):
        await provider.copy_document_relationships(twin, copy, fence=CopyFence(REV, REV))
    assert moved
    assert await _topics_of(provider, copy) == [], "nothing of the twin's rev-2 edges (or of rev-1's) was written"


async def test_a_copy_without_record_locks_takes_back_only_the_edges_it_created_and_still_has_as_it_wrote_them(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """ArangoDB has no record lock to take. The edge a copy created is removed again when a record moved, unless another writer
    rewrote it since (its document revision changed)."""
    provider, run = world
    if not isinstance(provider, ArangoHTTPProvider):
        return  # the Neo4j copy holds locks instead: see the two tests above
    org, twin, copy, topic = await _race_world(provider, run, "tag")
    fence = CopyFence(REV, REV)
    real_check = provider._copy_fence_holds
    calls: list[int] = []

    async def check(*args: Any, **kwargs: Any) -> bool:
        calls.append(1)
        if len(calls) == 2:  # after the writes: the copy's own next revision rewrites the edge, then the copy moves on
            with for_org(org, job="dup-test"):
                assert await provider.batch_create_edges([{**_topic_edge(copy, topic), "createdAtTimestamp": 99}], BELONGS_TO_TOPIC)
            assert await _move(provider, org, copy, "rev-2")
        return await real_check(*args, **kwargs)

    monkeypatch.setattr(provider, "_copy_fence_holds", check)
    with pytest.raises(CopyFenceError):
        await provider.copy_document_relationships(twin, copy, fence=fence)
    assert await _topics_of(provider, copy) == [topic], "an edge rewritten since the copy wrote it is not the copy's to take back"

    # without a rewrite the edge it created is taken back
    monkeypatch.undo()
    other = f"other-{run}"
    await _owed_copy(provider, other, org)
    calls.clear()

    async def move_then_check(*args: Any, **kwargs: Any) -> bool:
        calls.append(1)
        if len(calls) == 2:
            assert await _move(provider, org, twin, "rev-3")
        return await real_check(*args, **kwargs)

    monkeypatch.setattr(provider, "_copy_fence_holds", move_then_check)
    with pytest.raises(CopyFenceError):
        await provider.copy_document_relationships(twin, other, fence=CopyFence(REV, REV))
    assert await _topics_of(provider, other) == [], "the edge the copy created is taken back"
    monkeypatch.undo()
    assert await _move(provider, org, twin, REV)
    assert await provider.copy_document_relationships(twin, other, fence=CopyFence(REV, REV)) is True
    assert await _topics_of(provider, other) == [topic]


# ---- precedence among final siblings, and the entities settle's fence ------------------------------------------------------------------


async def test_a_skipped_sibling_outranks_a_failed_one_whatever_the_key_order(world) -> None:
    provider, run = world
    org = f"org-prec-{run}"
    await _twin(provider, f"a-skipped-{run}", org, extractionStatus="SKIPPED", reason="password_protected")
    await _twin(provider, f"b-failed-{run}", org, extractionStatus="FAILED", reason="parse_error")
    await _owed_copy(provider, f"copy-{run}", org)
    await _LegacyRig(provider, org).sweep_pass()
    copy = await _get(provider, f"copy-{run}")
    assert (copy["extractionStatus"], copy.get("reason")) == ("SKIPPED", "password_protected")


async def test_a_sibling_finalised_for_want_of_a_source_does_not_hide_a_failed_one(world) -> None:
    provider, run = world
    org = f"org-prec2-{run}"
    await _twin(provider, f"a-nosrc-{run}", org, extractionStatus="SKIPPED", reason="no_enrichment_source")
    await _twin(provider, f"b-failed-{run}", org, extractionStatus="FAILED", reason="parse_error")
    await _owed_copy(provider, f"copy-{run}", org)
    await _LegacyRig(provider, org).sweep_pass()
    copy = await _get(provider, f"copy-{run}")
    assert (copy["extractionStatus"], copy.get("reason")) == ("FAILED", ENRICHMENT_FAILED)


async def test_the_entities_legacy_settle_is_fenced_too(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """The twin moves to another revision after the entities settle chose it: the copy gets none of its mentions and stays owed."""
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.modules.named_entities.graph_writer import NamedEntityGraphWriter
    from tests.integration.graph_db.test_named_entity_graph_contract import (
        _org as mention_org,
    )

    provider, run = world
    org = f"org-ent-{run}"
    twin, copy = f"twin-{run}", f"copy-{run}"
    await _twin(provider, twin, org)
    with for_org(org, job="dup-test"):
        await NamedEntityGraphWriter(provider, GraphDataStore(logger, provider), logger).write(org, twin, [mention_org(org, "Acme")])
    await _owed_copy(provider, copy, org, **{CLASSIFY_OWED: None, CLASSIFY_DUE: None})
    real = provider.get_document
    moved: list[int] = []

    async def racing(key: str, collection: str, *args: Any, **kwargs: Any) -> Any:
        found = await real(key, collection, *args, **kwargs)
        if key == twin and collection == RECORDS and not moved:
            moved.append(1)
            assert await _move(provider, org, twin, "rev-moved")
        return found

    monkeypatch.setattr(provider, "get_document", racing)
    await _LegacyRig(provider, org).sweep_pass()
    monkeypatch.undo()

    assert moved
    with for_org(org, job="dup-test"):
        assert await provider.get_named_entities_for_record(copy) == [], "none of the twin's mentions were written"
    assert (await _get(provider, copy))[ENTITIES_OWED] is True, "and the copy stays owed"


# ---- a copy attached while the live schema could not take the owed markers ---------------------------------------------------------------


class _MemoryPlaces:
    def __init__(self) -> None:
        self.place: Any = None

    async def load(self, org_id: str) -> Any:
        from app.modules.pipeline.owed_repair import RepairPlace

        return self.place or RepairPlace()

    async def save(self, org_id: str, place: Any) -> None:
        self.place = place


async def test_a_copy_attached_in_the_upgrade_window_is_marked_owed_and_filled_once_the_schema_takes_the_markers(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy is attached while its twin's classification is still to run, in the shape ``copy_enrichment_fields`` gives a store whose
    schema lacks the markers (COMPLETED, nothing owed). The upgrade finishes: one pass marks it owed, the follower flow waits for the twin,
    and when the twin's classification ends the copy has its edges and its outcome, searchable all along."""
    from app.modules.pipeline.owed_repair import repair_unmarked_copies
    from app.services.graph_db.interface.graph_db_provider import copy_enrichment_fields

    provider, run = world
    org = f"org-window-{run}"
    twin, copy = f"twin-{run}", f"copy-{run}"
    await _twin(provider, twin, org, extractionStatus="QUEUED")
    window_shape = copy_enrichment_fields("COMPLETED", {"extractionStatus": "QUEUED", "contentRev": REV}, 1, entities_owed=True, owed_markers=False)
    assert window_shape == {"extractionStatus": "COMPLETED"}
    await _put(provider, _record(copy, org, indexingStatus="COMPLETED", contentRev=REV, virtualRecordId=f"vr-{org}", hasIndexedCopy=True, **window_shape))
    places = _MemoryPlaces()
    rig = _LegacyRig(provider, org)

    monkeypatch.setattr(provider, "has_owed_copy_schema_gate", lambda: True)  # only ArangoDB can narrow; the mechanics are the same on every store

    async def repair() -> Any:
        with for_org(org, job="dup-test"):
            return await repair_unmarked_copies(provider, org, places, entities_owed=False, now_ms=int(time.time() * 1000), seconds=20.0)

    first = await repair()
    assert first.marked == 1 and first.done
    marked = await _get(provider, copy)
    assert marked[CLASSIFY_OWED] is True and marked["extractionStatus"] == "NOT_STARTED" and marked["indexingStatus"] == "COMPLETED"

    await rig.sweep_pass()
    waiting = await _get(provider, copy)
    assert waiting[CLASSIFY_OWED] is True and waiting["extractionStatus"] == "NOT_STARTED", "the twin's classification has not ended: the copy waits"

    topic = await _give_topic(provider, org, run, twin)
    with for_org(org, job="dup-test"):
        assert await provider.update_node(twin, RECORDS, {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5})
    await rig.sweep_pass()
    filled = await _get(provider, copy)
    assert (filled["extractionStatus"], filled["indexingStatus"]) == ("COMPLETED", "COMPLETED")
    assert filled.get("lastExtractionTimestamp") and _present(filled, CLASSIFY_OWED, CLASSIFY_DUE) == []
    assert await _topics_of(provider, copy) == [topic], "the copy ends with the twin's edges"
    again = await repair()
    assert (again.marked, again.done) == (0, True), "a second pass has nothing to do"


async def test_the_repair_leaves_records_with_no_enrichment_to_take_alone(world, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.pipeline.owed_repair import repair_unmarked_copies

    provider, run = world
    monkeypatch.setattr(provider, "has_owed_copy_schema_gate", lambda: True)
    org = f"org-window2-{run}"
    await _put(provider, _record(f"lone-{run}", org, indexingStatus="COMPLETED", extractionStatus="COMPLETED", contentRev=REV, virtualRecordId=f"vr-{org}"))
    with for_org(org, job="dup-test"):
        result = await repair_unmarked_copies(provider, org, _MemoryPlaces(), entities_owed=True, now_ms=int(time.time() * 1000), seconds=20.0)  # type: ignore[arg-type]
    assert result.marked == 0 and result.done
    lone = await _get(provider, f"lone-{run}")
    assert lone["extractionStatus"] == "COMPLETED" and _present(lone, CLASSIFY_OWED, ENTITIES_OWED) == []


async def test_an_unmarked_window_copy_is_not_taken_as_the_source_of_an_owed_copy(world) -> None:
    """Before the repair reaches it, a copy attached in the window (COMPLETED, never stamped, owing nothing, no edges) sits beside the twin.
    An owed copy of the same content settles from the stamped twin and gets its edges, not from the window copy and nothing."""
    provider, run = world
    org = f"org-srcstamp-{run}"
    await _twin(provider, f"z-twin-{run}", org, lastExtractionTimestamp=5)
    topic = await _give_topic(provider, org, run, f"z-twin-{run}")
    await _put(provider, _record(f"a-window-{run}", org, indexingStatus="COMPLETED", extractionStatus="COMPLETED", contentRev=REV, virtualRecordId=f"vr-{org}", hasIndexedCopy=True))
    await _owed_copy(provider, f"m-copy-{run}", org)
    await _LegacyRig(provider, org).sweep_pass()
    copy = await _get(provider, f"m-copy-{run}")
    assert copy["extractionStatus"] == "COMPLETED" and _present(copy, CLASSIFY_OWED) == []
    assert await _topics_of(provider, f"m-copy-{run}") == [topic], "the owed copy took the twin's edges"


async def test_a_copy_with_only_an_unmarked_window_copy_beside_it_has_no_source_and_is_ended_for_want_of_one(world) -> None:
    provider, run = world
    org = f"org-srcstamp2-{run}"
    await _put(provider, _record(f"a-window-{run}", org, indexingStatus="COMPLETED", extractionStatus="COMPLETED", contentRev=REV, virtualRecordId=f"vr-{org}", hasIndexedCopy=True))
    await _owed_copy(provider, f"m-copy-{run}", org)
    await _LegacyRig(provider, org).sweep_pass()
    copy = await _get(provider, f"m-copy-{run}")
    assert (copy["extractionStatus"], copy.get("reason")) == ("SKIPPED", "no_enrichment_source")


def _old_release_copy(key: str, org: str) -> dict[str, Any]:
    """A duplicate promoted by a release up to 1.3.0 (``update_queued_duplicates_status``): COMPLETED, never stamped; the reconciler then
    copied its twin's edges onto it."""
    return _record(key, org, indexingStatus="COMPLETED", extractionStatus="COMPLETED", lastIndexTimestamp=1, isDirty=False, virtualRecordId=f"vr-{org}", contentRev=REV)


async def test_an_old_release_copy_with_edges_is_a_source_when_its_original_is_gone(world) -> None:
    """The stamped original was deleted or moved; an unstamped duplicate of an older release holds the enrichment. A new owed copy takes it."""
    provider, run = world
    org = f"org-oldsrc-{run}"
    await _put(provider, _old_release_copy(f"a-old-{run}", org))
    topic = await _give_topic(provider, org, run, f"a-old-{run}")
    await _owed_copy(provider, f"m-new-{run}", org)
    await _LegacyRig(provider, org).sweep_pass()
    new = await _get(provider, f"m-new-{run}")
    assert (new["extractionStatus"], new.get("reason")) == ("COMPLETED", None)
    assert await _topics_of(provider, f"m-new-{run}") == [topic]


async def test_an_old_release_copy_with_only_mentions_is_a_source_too(world) -> None:
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.modules.named_entities.graph_writer import NamedEntityGraphWriter
    from tests.integration.graph_db.test_named_entity_graph_contract import (
        _org as mention_org,
    )

    provider, run = world
    org = f"org-oldment-{run}"
    await _put(provider, _old_release_copy(f"a-old-{run}", org))
    with for_org(org, job="dup-test"):
        await NamedEntityGraphWriter(provider, GraphDataStore(logger, provider), logger).write(org, f"a-old-{run}", [mention_org(org, "Acme")])
    await _owed_copy(provider, f"m-new-{run}", org, **{CLASSIFY_OWED: None, CLASSIFY_DUE: None})
    await _LegacyRig(provider, org).sweep_pass()
    new = await _get(provider, f"m-new-{run}")
    assert new["extractionStatus"] != "SKIPPED" and _present(new, ENTITIES_OWED) == []
    with for_org(org, job="dup-test"):
        assert [row["name"] for row in await provider.get_named_entities_for_record(f"m-new-{run}")] == ["Acme"]



async def test_a_skipped_sibling_that_is_classified_after_the_group_read_does_not_finalise_the_copies(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The group is read once per pass; a sibling that ends COMPLETED with edges after that read must not leave the copies SKIPPED."""
    provider, run = world
    org = f"org-moved-{run}"
    await _twin(provider, f"twin-{run}", org, extractionStatus="SKIPPED", reason="nothing_to_classify")
    keys = [f"copy{i}-{run}" for i in range(3)]
    for key in keys:
        await _owed_copy(provider, key, org)
    real = FollowerEnrichment.read_legacy_group

    async def read_then_classify(self: FollowerEnrichment, vrid: str) -> Any:
        group = await real(self, vrid)
        await _give_topic(provider, org, run, f"twin-{run}")
        with for_org(org, job="dup-legacy-rig"):
            assert await provider.update_node(
                f"twin-{run}", RECORDS, {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 9, "reason": None}
            )
        return group

    monkeypatch.setattr(FollowerEnrichment, "read_legacy_group", read_then_classify)
    rig = _LegacyRig(provider, org)
    await rig.sweep_pass()
    for key in keys:
        assert (await _get(provider, key)).get(CLASSIFY_OWED) is True, "a copy was finalised on the outcome the sibling had before it moved"
    monkeypatch.undo()
    await rig.sweep_pass()
    for key in keys:
        row = await _get(provider, key)
        assert row.get("extractionStatus") == "COMPLETED" and not row.get(CLASSIFY_OWED)
        assert await _topics_of(provider, key), "the next pass gives the copy the topic the sibling now holds"


async def _after(monkeypatch: pytest.MonkeyPatch, name: str, action: Any, *, when: Any = lambda result: True) -> list[int]:
    """Runs ``action`` once, right after the named enrichment method returns a result ``when`` accepts."""
    fired: list[int] = []
    real = getattr(FollowerEnrichment, name)

    async def hooked(self: FollowerEnrichment, *args: Any, **kwargs: Any) -> Any:
        result = await real(self, *args, **kwargs)
        if not fired and when(result):
            fired.append(1)
            await action()
        return result

    monkeypatch.setattr(FollowerEnrichment, name, hooked)
    return fired


async def _states_of(provider: IGraphDBProvider, keys: list[str]) -> list[tuple[Any, Any, list[str]]]:
    return [
        ((row := await _get(provider, key)).get("extractionStatus"), row.get(CLASSIFY_OWED), await _topics_of(provider, key))
        for key in keys
    ]


async def test_a_skipped_sibling_deleted_after_the_group_read_keeps_the_copies_owed(world, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, run = world
    org = f"org-gone-{run}"
    await _twin(provider, f"twin-{run}", org, extractionStatus="SKIPPED", reason="nothing_to_classify")
    keys = [f"copy{i}-{run}" for i in range(3)]
    for key in keys:
        await _owed_copy(provider, key, org)

    async def delete() -> None:
        with for_org(org, job="dup-legacy-rig"):
            await provider.delete_nodes([f"twin-{run}"], RECORDS)

    fired = await _after(monkeypatch, "read_legacy_group", delete)
    await _LegacyRig(provider, org).sweep_pass()
    assert fired and all(owed is True for _, owed, _t in await _states_of(provider, keys)), "a copy was finalised on a sibling that no longer exists"


async def test_a_sibling_that_gains_a_topic_after_the_first_copy_settled_is_not_missed(world, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, run = world
    org = f"org-edge-{run}"
    await _twin(provider, f"twin-{run}", org, extractionStatus="SKIPPED", reason="nothing_to_classify")
    await _twin(provider, f"sib-{run}", org, lastExtractionTimestamp=None)  # COMPLETED, unstamped, no edges: not a source yet
    keys = [f"copy{i}-{run}" for i in range(3)]
    for key in keys:
        await _owed_copy(provider, key, org)

    async def gains_a_topic() -> None:
        await _give_topic(provider, org, run, f"sib-{run}")

    fired = await _after(monkeypatch, "_finish", gains_a_topic)
    rig = _LegacyRig(provider, org)
    await rig.sweep_pass()
    assert fired
    states = await _states_of(provider, keys)
    # At most the copy settled before the topic existed is finalised without it; the others wait or take it.
    assert sum(1 for status, owed, topics in states if status == "SKIPPED" and not owed and not topics) <= 1, states
    # The sibling's own classification completing (here: the twin's) re-owes that one copy, and the next pass gives it the topic.
    await rig.enrichment.reowe_finalised_copies(org, f"vr-{org}", REV)
    await rig.sweep_pass()
    await rig.sweep_pass()
    for key, (status, owed, topics) in zip(keys, await _states_of(provider, keys), strict=True):
        assert not owed and topics, f"{key} ends with no owed marker and the topic: {(status, owed, topics)}"


async def test_a_twin_classified_between_the_recheck_and_the_write_gives_the_finalised_copy_its_topic_afterwards(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The window left after the re-check: the copy is finalised SKIPPED, then the twin's COMPLETED classification re-owes it."""
    provider, run = world
    org = f"org-heal-{run}"
    await _twin(provider, f"twin-{run}", org, extractionStatus="SKIPPED", reason="nothing_to_classify")
    keys = [f"copy{i}-{run}" for i in range(2)]
    for key in keys:
        await _owed_copy(provider, key, org)

    async def classify() -> None:
        await _give_topic(provider, org, run, f"twin-{run}")
        with for_org(org, job="dup-legacy-rig"):
            assert await provider.update_node(
                f"twin-{run}", RECORDS, {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 9, "reason": None}
            )

    fired = await _after(monkeypatch, "_snapshot_current", classify, when=lambda result: result is True)
    rig = _LegacyRig(provider, org)
    await rig.sweep_pass()
    assert fired
    assert (await _states_of(provider, keys))[0][0] == "SKIPPED", "the race leaves the copy finalised: the window this test closes afterwards"
    monkeypatch.undo()
    assert await rig.enrichment.reowe_finalised_copies(org, f"vr-{org}", REV) >= 1
    await rig.sweep_pass()
    await rig.sweep_pass()
    for key, (status, owed, topics) in zip(keys, await _states_of(provider, keys), strict=True):
        assert status == "COMPLETED" and not owed and topics, f"{key}: {(status, owed, topics)}"


async def test_a_sibling_without_a_final_outcome_that_gains_a_topic_after_the_first_copy_settled_does_not_finalise_the_rest(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The no-source path: the only sibling is unstamped COMPLETED with no edges, and gains a topic after the first copy settled."""
    provider, run = world
    org = f"org-nosrc-{run}"
    await _twin(provider, f"sib-{run}", org, lastExtractionTimestamp=None)
    keys = [f"copy{i}-{run}" for i in range(3)]
    for key in keys:
        await _owed_copy(provider, key, org)

    async def gains_a_topic() -> None:
        await _give_topic(provider, org, run, f"sib-{run}")

    fired = await _after(monkeypatch, "_finish", gains_a_topic)
    await _LegacyRig(provider, org).sweep_pass()
    states = await _states_of(provider, keys)
    assert fired and all(not (status == "SKIPPED" and not owed) for status, owed, _t in states[1:]), states


_FINAL = {"extractionStatus": "SKIPPED", "reason": "no_enrichment_source"}


async def _heal_rig(provider: IGraphDBProvider, org: str, run: str) -> _LegacyRig:
    await _twin(provider, f"twin-{run}", org)
    await _give_topic(provider, org, run, f"twin-{run}")
    return _LegacyRig(provider, org)


async def _heal(rig: _LegacyRig, org: str) -> int:
    with for_org(org, job="dup-legacy-rig"):
        return await rig.enrichment.reowe_finalised_copies(org, f"vr-{org}", REV)


async def test_the_heal_marks_finalised_copies_once_and_the_next_pass_gives_them_the_topic(world) -> None:
    provider, run = world
    org = f"org-heal0-{run}"
    rig = await _heal_rig(provider, org, run)
    await _twin(provider, f"skip-{run}", org, **_FINAL)
    await _twin(provider, f"fail-{run}", org, extractionStatus="FAILED")
    keys = [f"skip-{run}", f"fail-{run}"]
    assert await _heal(rig, org) == 2 and await _heal(rig, org) == 0
    await rig.sweep_pass()
    for key, (status, owed, topics) in zip(keys, await _states_of(provider, keys), strict=True):
        assert status == "COMPLETED" and not owed and topics, key
        assert (await _get(provider, key)).get("reason") is None


async def test_the_heal_does_not_reach_another_organisations_record_of_the_same_virtual_record(world) -> None:
    provider, run = world
    org, other = f"org-heal1-{run}", f"org-heal1b-{run}"
    rig = await _heal_rig(provider, org, run)
    await _twin(provider, f"foreign-{run}", other, virtualRecordId=f"vr-{org}", **_FINAL)
    assert await _heal(rig, org) == 0
    with for_org(other, job="dup-legacy-rig"):
        row = await provider.get_document(f"foreign-{run}", RECORDS)
    assert row.get("extractionStatus") == "SKIPPED" and not row.get(CLASSIFY_OWED)


@pytest.mark.parametrize("variant", ["other_rev", "deleted", "mid_attach", "completed", "empty", "failed_kept_marker"])
async def test_the_heal_leaves_these_records_as_they_are(world, variant: str) -> None:
    provider, run = world
    org = f"org-heal{variant.replace('_', '')}-{run}"
    rig = await _heal_rig(provider, org, run)
    fields: dict[str, Any] = {
        "other_rev": {**_FINAL, "contentRev": "rev-other"},
        "deleted": {**_FINAL, "isDeleted": True},
        "mid_attach": {**_FINAL, "indexingStatus": "IN_PROGRESS"},
        "completed": {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": 7},
        "empty": {"extractionStatus": "EMPTY"},
        "failed_kept_marker": {"extractionStatus": "FAILED", CLASSIFY_OWED: True, "classifyOwedDueAt": 10**13},
    }[variant]
    await _twin(provider, f"c-{run}", org, **fields)
    before = await _get(provider, f"c-{run}")
    assert await _heal(rig, org) == 0
    after = await _get(provider, f"c-{run}")
    changed = {k: (before.get(k), after.get(k)) for k in set(before) | set(after) if before.get(k) != after.get(k) and not k.startswith("_")}
    assert not changed, f"{variant} was changed: {changed}"


async def test_the_heal_does_not_overwrite_a_copy_that_changed_after_the_group_read(world, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, run = world
    org = f"org-heal5-{run}"
    rig = await _heal_rig(provider, org, run)
    await _twin(provider, f"c-{run}", org, **_FINAL)

    async def change() -> None:
        assert await provider.update_node(f"c-{run}", RECORDS, {"reason": "changed_meanwhile"})

    fired = await _after(monkeypatch, "read_legacy_group", change)
    assert await _heal(rig, org) == 0 and fired
    row = await _get(provider, f"c-{run}")
    assert row.get("reason") == "changed_meanwhile" and not row.get(CLASSIFY_OWED)


async def test_owed_since_leaves_with_the_last_marker_and_with_an_orphan_cleanup(world) -> None:
    provider, run = world
    org = f"org-since-{run}"
    await _owed_copy(provider, f"both-{run}", org, **{OWED_SINCE_FIELD: 1})
    with for_org(org, job="dup-test"):
        assert await provider.settle_owed_copy(f"both-{run}", REV, "classify", {"extractionStatus": "COMPLETED"})
    assert (await _get(provider, f"both-{run}"))[OWED_SINCE_FIELD] == 1, "the entities marker is still owed"
    with for_org(org, job="dup-test"):
        assert await provider.settle_owed_copy(f"both-{run}", REV, "entities", {})
    assert _present(await _get(provider, f"both-{run}"), OWED_SINCE_FIELD) == []

    await _owed_copy(provider, f"kept-{run}", org, **{ENTITIES_OWED: None, ENTITIES_DUE: None, OWED_SINCE_FIELD: 1})
    with for_org(org, job="dup-test"):
        assert await provider.settle_owed_copy(f"kept-{run}", REV, "classify", {"extractionStatus": "FAILED"}, keep_marker=True)
    assert (await _get(provider, f"kept-{run}"))[OWED_SINCE_FIELD] == 1, "a FAILED classification keeps its marker, so it still owes"

    await _owed_copy(provider, f"orphan-{run}", org, indexingStatus="QUEUED", **{OWED_SINCE_FIELD: 1})
    with for_org(org, job="dup-test"):
        assert await provider.remove_orphan_owed_markers(f"orphan-{run}", REV)
    assert _present(await _get(provider, f"orphan-{run}"), OWED_SINCE_FIELD) == []
