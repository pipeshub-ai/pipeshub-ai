"""Stage states against real Neo4j and ArangoDB (UNIT-ST-01..05 on the engines, RACE-01/02).

Exactly-once dispatch rests on two database guarantees: a unique insert succeeds for one
concurrent caller, and a compare-and-set succeeds for one. Neo4j can lose updates when a
status predicate is read before the write lock, so both guarantees are checked on the real
engines, with the real Arango schema, rather than on mocks.

Uses the same throwaway engines as test_ensure_nodes_it.py; each test skips when its
engine's variable (NEO4J_IT_URI, ARANGO_IT_URL) is unset.
"""

import asyncio
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.config.constants.neo4j import collection_to_label
from app.modules.pipeline.coordinator import (
    Coordinator,
    FollowerRedrive,
    Representative,
)
from app.modules.pipeline.models import Priority, StageJob, StageState, StageStatePatch
from app.modules.pipeline.policy import DEFAULT_POLICY, PipelinePolicy
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.state import GraphStageStateStore
from app.modules.pipeline.worker import StageJobHandler
from app.schema.arango.documents import stage_state_schema
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.messaging.config import StreamMessage
from app.services.resource_governor.models import ParseTier
from tests.support import it_backends
from tests.unit.modules.pipeline.fakes import (
    ClassifyStage,
    RecordingHeadlines,
    RecordingProducer,
    StubIO,
)

pytestmark = pytest.mark.integration

NEO4J_PASSWORD = os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")
ARANGO_PASSWORD = os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")

STAGES = CollectionNames.STAGE_STATES.value
RECORDS = CollectionNames.RECORDS.value
MAPPING = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
ORG = "stage-it"
OTHER_ORG = "stage-it-other"
CONCURRENT = 30
_logger = logging.getLogger("stage-states-it")


def _document(vrid: str, *, status: ProgressStatus = ProgressStatus.QUEUED, updated_at_ms: int = 1, org: str = ORG) -> dict[str, object]:
    job = StageJob(
        stage="classify", stage_version=1, org_id=org, virtual_record_id=vrid, rev="rev-a",
        record_ids=("rec-1",), connector_id="conn-1", tier=ParseTier.LIGHT, priority=Priority.BULK, trigger="embed",
        text_digest="t", blocks_digest="b", text_chars=10, has_tables=False, has_images=False,
    )
    document = StageState.from_job(job, status, updated_at_ms).model_dump(mode="json", by_alias=True)
    document["id"] = document.pop("key")
    return document


def _org_of(provider: IGraphDBProvider) -> str:
    """The org a store reports for a state written here: the document's on Neo4j and ArangoDB (the PostgreSQL module overrides it)."""
    return ORG


@pytest.fixture
async def neo4j(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Neo4jProvider]:
    neo4j_uri = it_backends.endpoint("NEO4J_IT_URI")
    monkeypatch.setenv("NEO4J_URI", neo4j_uri)
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    provider = Neo4jProvider(_logger, AsyncMock())
    if not await provider.connect():
        pytest.skip(f"Neo4j not reachable at {neo4j_uri}")
    assert provider.client is not None
    for label in (collection_to_label(STAGES), collection_to_label(RECORDS)):
        await provider.client.execute_query(
            f"CREATE CONSTRAINT {label.lower()}_id_unique IF NOT EXISTS FOR (n:{label}) REQUIRE n.id IS UNIQUE"
        )
    yield provider
    await provider.client.execute_query(
        f"MATCH (n) WHERE (n:{collection_to_label(STAGES)} OR n:{collection_to_label(RECORDS)}) "
        "AND n.orgId IN $orgs DETACH DELETE n",
        parameters={"orgs": [ORG, OTHER_ORG]},
    )
    await provider.disconnect()


@pytest.fixture
async def arango() -> AsyncIterator[ArangoHTTPProvider]:
    arango_url = it_backends.endpoint("ARANGO_IT_URL")
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={
        "url": arango_url, "username": "root", "password": ARANGO_PASSWORD, "db": "ensure_it",
    })
    provider = ArangoHTTPProvider(_logger, config)
    if not await provider.connect():
        pytest.skip(f"ArangoDB not reachable at {arango_url}")
    client = provider.http_client
    assert client is not None
    if await client.has_collection(STAGES):
        await client.update_collection_schema(STAGES, stage_state_schema)
    else:
        await client.create_collection(STAGES, edge=False, schema=stage_state_schema)
    for collection in (RECORDS, MAPPING):
        if not await client.has_collection(collection):
            await client.create_collection(collection, edge=False, schema=None)
    yield provider
    for collection in (STAGES, RECORDS):
        await client.execute_aql(
            "FOR d IN @@c FILTER d.orgId IN @orgs REMOVE d IN @@c", {"@c": collection, "orgs": [ORG, OTHER_ORG]}
        )
    await provider.disconnect()


@pytest.fixture(params=["neo4j", "arango"])
def provider(request: pytest.FixtureRequest) -> IGraphDBProvider:
    return request.getfixturevalue(request.param)


async def _insert_record(provider: IGraphDBProvider, record_id: str, rev: str, **fields: object) -> None:
    document = {"orgId": ORG, "contentRev": rev, **fields}
    if isinstance(provider, Neo4jProvider):
        assert provider.client is not None
        await provider.client.execute_query(
            f"CREATE (n:{collection_to_label(RECORDS)} {{id: $id}}) SET n += $doc",
            parameters={"id": record_id, "doc": document},
        )
    else:
        assert isinstance(provider, ArangoHTTPProvider) and provider.http_client is not None
        await provider.http_client.execute_aql(
            "INSERT MERGE(@doc, {_key: @id}) INTO @@c",
            {"@c": RECORDS, "id": record_id, "doc": document},
        )


@pytest.mark.asyncio
async def test_concurrent_creates_of_one_key_succeed_exactly_once(provider: IGraphDBProvider) -> None:
    document = _document(str(uuid.uuid4()))
    results = await asyncio.gather(*(provider.stage_state_create(dict(document)) for _ in range(CONCURRENT)))
    assert results.count(True) == 1
    stored = await provider.stage_state_get(str(document["id"]))
    assert stored is not None and stored["status"] == "QUEUED"


@pytest.mark.asyncio
async def test_concurrent_compare_and_sets_succeed_exactly_once(provider: IGraphDBProvider) -> None:
    document = _document(str(uuid.uuid4()))
    assert await provider.stage_state_create(document)
    key = str(document["id"])
    results = await asyncio.gather(
        *(
            provider.stage_state_compare_and_set(key, "QUEUED", "IN_PROGRESS", {"workerId": f"w{i}", "updatedAtMs": 2})
            for i in range(CONCURRENT)
        )
    )
    assert results.count(True) == 1
    stored = await provider.stage_state_get(key)
    assert stored is not None and stored["status"] == "IN_PROGRESS"
    winner = results.index(True)
    assert stored["workerId"] == f"w{winner}"


@pytest.mark.asyncio
async def test_a_stale_scan_returns_each_state_with_the_org_it_was_written_under(provider: IGraphDBProvider) -> None:
    """Two orgs' states in one scan: each carries its own org, so the sweep binds each follow-up to the right one."""
    other = OTHER_ORG
    mine, theirs = str(uuid.uuid4()), str(uuid.uuid4())
    assert await provider.stage_state_create(_document(mine, updated_at_ms=5))
    assert await provider.stage_state_create(_document(theirs, updated_at_ms=5, org=other))
    stale = await provider.stage_states_stale(["QUEUED"], 6, 1000)
    got = {s["virtualRecordId"]: s.get("orgId") for s in stale if s["virtualRecordId"] in (mine, theirs)}
    assert got == {mine: ORG, theirs: other}


@pytest.mark.asyncio
async def test_the_org_of_a_virtual_record_is_read_from_its_stage_states(provider: IGraphDBProvider) -> None:
    vrid = str(uuid.uuid4())
    assert await provider.stage_state_org_for_virtual_record(vrid) is None
    assert await provider.stage_state_create(_document(vrid))
    assert await provider.stage_state_org_for_virtual_record(vrid) == ORG


@pytest.mark.asyncio
async def test_a_stored_state_round_trips_through_the_model(provider: IGraphDBProvider) -> None:
    document = _document(str(uuid.uuid4()))
    assert await provider.stage_state_create(document)
    stored = await provider.stage_state_get(str(document["id"]))
    assert stored is not None
    stored["key"] = stored.pop("id")
    state = StageState.model_validate(stored)
    assert state.tier is ParseTier.LIGHT and state.record_ids == ("rec-1",)


@pytest.mark.asyncio
async def test_stale_scan_returns_the_oldest_first(provider: IGraphDBProvider) -> None:
    vrid = str(uuid.uuid4())
    for stage, updated in (("classify", 30), ("entities", 10), ("summary-embed", 20)):
        document = _document(vrid, updated_at_ms=updated)
        document["id"] = f"{vrid}:rev-a:{stage}"
        document["stage"] = stage
        assert await provider.stage_state_create(document)
    stale = await provider.stage_states_stale(["QUEUED"], 25, 10)
    mine = [s["stage"] for s in stale if s["virtualRecordId"] == vrid]
    assert mine == ["entities", "summary-embed"]
    # The sweep binds each state's follow-up to the org the state was written under.
    assert {s.get("orgId") for s in stale if s["virtualRecordId"] == vrid} == {_org_of(provider)}
    assert {s["stage"] for s in await provider.stage_states_for_revision(vrid, "rev-a")} == {
        "classify", "entities", "summary-embed",
    }


@pytest.mark.asyncio
async def test_the_pointer_reads_carry_the_mappings_org(provider: IGraphDBProvider) -> None:
    mapping = MAPPING
    key = f"zz-{uuid.uuid4()}"
    assert await provider.batch_upsert_nodes(
        [{"_key": key, "orgId": ORG, "documentId": "d", "switchSeq": 1, "currentRev": "r2"}], mapping
    )
    try:
        switch = await provider.get_switch_pointers(key[:-1], 5)
        revision = await provider.get_revision_pointers(key[:-1], 5)
        assert [p["orgId"] for p in switch if p["virtualRecordId"] == key] == [ORG]
        assert [p["orgId"] for p in revision if p["virtualRecordId"] == key] == [ORG]
    finally:
        await provider.delete_nodes([key], mapping)


@pytest.mark.asyncio
async def test_record_fields_are_written_only_on_the_current_revision(provider: IGraphDBProvider) -> None:
    current, moved_on = f"rec-{uuid.uuid4()}", f"rec-{uuid.uuid4()}"
    await _insert_record(provider, current, "rev-a")
    await _insert_record(provider, moved_on, "rev-b")
    updated = await provider.compare_and_set_record_fields(
        [current, moved_on], "rev-a", {"extractionStatus": "COMPLETED"}
    )
    assert updated == [current]


@pytest.mark.asyncio
async def test_a_compare_and_set_for_an_earlier_run_is_refused(provider: IGraphDBProvider) -> None:
    """A run settles only the state it claimed: a later claim (attempt + 1) fences it out."""
    document = _document(str(uuid.uuid4()))
    assert await provider.stage_state_create(document)
    key = str(document["id"])
    assert await provider.stage_state_compare_and_set(
        key, "QUEUED", "IN_PROGRESS", {"attempt": 1, "workerId": "a"}, expected_attempt=0
    )
    # The sweeper re-queues it and another worker claims it as attempt 2.
    assert await provider.stage_state_compare_and_set(key, "IN_PROGRESS", "QUEUED", {"workerId": None})
    assert await provider.stage_state_compare_and_set(
        key, "QUEUED", "IN_PROGRESS", {"attempt": 2, "workerId": "b"}, expected_attempt=1
    )
    # The first run comes back and tries to settle its attempt: refused, nothing written.
    assert not await provider.stage_state_compare_and_set(
        key, "IN_PROGRESS", "COMPLETED", {"workerId": None}, expected_attempt=1
    )
    stored = await provider.stage_state_get(key)
    assert stored is not None and (stored["status"], stored["attempt"], stored["workerId"]) == ("IN_PROGRESS", 2, "b")
    # The owner settles; no attempt given still means status alone, as before.
    assert await provider.stage_state_compare_and_set(key, "IN_PROGRESS", "COMPLETED", {}, expected_attempt=2)
    assert await provider.stage_state_compare_and_set(key, "COMPLETED", "COMPLETED", {})


@pytest.mark.asyncio
async def test_a_null_field_clears_the_stored_value(provider: IGraphDBProvider) -> None:
    """A claim wipes the previous run's fingerprint, output and reason, and a COMPLETED
    headline clears the record's reason: a null in the patch must remove the stored value
    (Neo4j `SET n += {k: null}` removes `k`; Arango `UPDATE` stores null)."""
    document = _document(str(uuid.uuid4()), status=ProgressStatus.COMPLETED)
    document.update(fingerprint="fp-old", output="{\"kept\": true}", reason="old", workerId="w0", finishedAtMs=5)
    assert await provider.stage_state_create(document)
    key = str(document["id"])
    claim = StageStatePatch(
        worker_id="w1", attempt=1, started_at_ms=6, finished_at_ms=None, fingerprint=None, output=None, reason=None
    )
    assert await provider.stage_state_compare_and_set(
        key, "COMPLETED", "IN_PROGRESS", claim.fields(), expected_attempt=0
    )
    stored = await provider.stage_state_get(key)
    assert stored is not None and stored["workerId"] == "w1"
    for cleared in ("fingerprint", "output", "reason", "finishedAtMs"):
        assert stored.get(cleared) is None, cleared

    record_id = f"rec-{uuid.uuid4()}"
    await _insert_record(provider, record_id, "rev-a")
    assert await provider.compare_and_set_record_fields([record_id], "rev-a", {"reason": "failed once"}) == [record_id]
    assert await provider.compare_and_set_record_fields([record_id], "rev-a", {"reason": None}) == [record_id]
    assert (await provider.get_document(record_id, RECORDS) or {}).get("reason") is None


@pytest.mark.asyncio
async def test_an_enrichment_reason_lands_only_on_a_searchable_record(provider: IGraphDBProvider) -> None:
    """`if_searchable` is written only where indexingStatus is COMPLETED: a record that could not be
    indexed keeps the reason why, whatever the AI step writes or clears afterwards."""
    failed, searchable = f"rec-{uuid.uuid4()}", f"rec-{uuid.uuid4()}"
    await _insert_record(provider, failed, "rev-a", indexingStatus="FAILED", reason="Access denied")
    await _insert_record(provider, searchable, "rev-a", indexingStatus="COMPLETED", reason="old")

    written = await provider.compare_and_set_record_fields(
        [failed, searchable], "rev-a", {"extractionStatus": "FAILED"}, if_searchable={"reason": "No summary"}
    )
    assert sorted(written) == sorted([failed, searchable])
    stored = {rid: await provider.get_document(rid, RECORDS) or {} for rid in (failed, searchable)}
    assert (stored[failed]["extractionStatus"], stored[failed]["reason"]) == ("FAILED", "Access denied")
    assert (stored[searchable]["extractionStatus"], stored[searchable]["reason"]) == ("FAILED", "No summary")

    await provider.compare_and_set_record_fields(
        [failed, searchable], "rev-a", {"extractionStatus": "COMPLETED"}, if_searchable={"reason": None}
    )
    assert (await provider.get_document(failed, RECORDS) or {}).get("reason") == "Access denied"
    assert (await provider.get_document(searchable, RECORDS) or {}).get("reason") is None


def _entities_state(vrid: str, status: ProgressStatus) -> dict[str, object]:
    job = StageJob(
        stage="entities", stage_version=1, org_id=ORG, virtual_record_id=vrid, rev="rev-a",
        record_ids=("rec-1",), connector_id="conn-1", tier=ParseTier.LIGHT, priority=Priority.BULK, trigger="embed",
        text_digest="t", blocks_digest="b", text_chars=10, has_tables=False, has_images=False,
    )
    document = StageState.from_job(job, status, 1).model_dump(mode="json", by_alias=True)
    document["id"] = document.pop("key")
    return document


@pytest.mark.asyncio
async def test_the_kept_extraction_round_trips_and_only_a_completed_state_takes_a_new_one(
    provider: IGraphDBProvider,
) -> None:
    """The entities stage keeps its extraction in its state's output; a re-extraction replaces
    it only on a COMPLETED state, never under a run in progress."""
    from app.modules.named_entities.domain.models import NamedEntityExtraction
    from app.modules.named_entities.kept import keep_extraction, read_kept_extraction

    done, running = str(uuid.uuid4()), str(uuid.uuid4())
    assert await provider.stage_state_create(_entities_state(done, ProgressStatus.COMPLETED))
    assert await provider.stage_state_create(_entities_state(running, ProgressStatus.IN_PROGRESS))
    extraction = NamedEntityExtraction(status="PARTIAL", strategy="single_call", termination_reason="single_call")

    assert await keep_extraction(provider, done, "rev-a", extraction) is True
    assert await keep_extraction(provider, running, "rev-a", extraction) is False

    kept = await read_kept_extraction(provider, done, "rev-a")
    assert kept is not None and kept.status == "PARTIAL"
    assert await read_kept_extraction(provider, running, "rev-a", {"status": "COMPLETED"}) is None
    # No state for the revision: the legacy section is the record's.
    assert (await read_kept_extraction(provider, done, "rev-b", {"status": "COMPLETED"})).status == "COMPLETED"


@pytest.mark.asyncio
async def test_a_large_kept_output_round_trips(provider: IGraphDBProvider) -> None:
    vrid = str(uuid.uuid4())
    assert await provider.stage_state_create(_entities_state(vrid, ProgressStatus.COMPLETED))
    output = json.dumps({"status": "COMPLETED", "padding": "x" * (1 << 20)})
    key = f"{vrid}:rev-a:entities"
    completed = ProgressStatus.COMPLETED.value

    assert await provider.stage_state_compare_and_set(key, completed, completed, {"output": output})

    stored = await provider.stage_state_get(key)
    assert stored is not None and stored["output"] == output


@pytest.mark.asyncio
async def test_a_paused_output_is_kept_apart_from_the_finished_one_and_cleared(provider: IGraphDBProvider) -> None:
    """Every backend stores ``pausedOutput`` beside ``output``, returns it and drops it."""
    vrid = str(uuid.uuid4())
    assert await provider.stage_state_create(_entities_state(vrid, ProgressStatus.IN_PROGRESS))
    key, running, paused = f"{vrid}:rev-a:entities", ProgressStatus.IN_PROGRESS.value, ProgressStatus.PAUSED.value

    kept = {"pausedOutput": '{"summary": "s"}', "pausedFingerprint": "fp"}
    assert await provider.stage_state_compare_and_set(key, running, paused, kept)
    stored = await provider.stage_state_get(key)
    assert stored is not None and {k: stored.get(k) for k in kept} == kept and not stored.get("output")

    assert await provider.stage_state_compare_and_set(key, paused, running, dict.fromkeys(kept))
    cleared = await provider.stage_state_get(key)
    assert cleared is not None and all(cleared.get(k) is None for k in kept)


@pytest.mark.asyncio
async def test_a_forced_request_is_answered_once_and_an_ordinary_claim_does_not_forget_the_answer(provider: IGraphDBProvider) -> None:
    """Every backend keeps the id of a forced request and of the last one answered, so the copies of its job left over run nothing."""
    stage, producer, registry = ClassifyStage(), RecordingProducer(), StageRegistry()
    registry.register_external("embed")
    registry.register(stage)
    states, headlines = GraphStageStateStore(provider), RecordingHeadlines()
    coordinator = Coordinator(registry, states, headlines, producer, policy_for=lambda _org: DEFAULT_POLICY, logger=_logger)
    handler = StageJobHandler(registry, states, headlines, coordinator, StubIO, logger=_logger, worker_id="w1")
    document = _document(str(uuid.uuid4()), org=_org_of(provider))
    document["key"] = document.pop("id")
    job = StageState.model_validate(document).to_job()

    async def deliver(payload: dict[str, object]) -> StageState:
        async for _ in handler(StreamMessage(eventType="stageJob", payload=payload)):
            pass
        state = await states.get(job.state_key)
        assert state is not None
        return state

    assert await coordinator.redrive(job.view, "classify", priority=Priority.BULK, force=True) is not None
    forced = producer.jobs()[-1]
    assert forced["force"] is True and forced["forceId"]
    for _ in range(2):
        state = await deliver(forced)
        assert (stage.runs, state.status, state.force_answered) == (1, ProgressStatus.COMPLETED, (forced["forceId"],))

    assert await coordinator.redrive(job.view, "classify", priority=Priority.BULK, force=False) is not None
    claimed = await states.get(job.state_key)
    assert claimed is not None and (claimed.force, claimed.force_id, claimed.force_answered) == (False, None, (forced["forceId"],))
    state = await deliver(forced)
    assert (stage.runs, state.status) == (1, ProgressStatus.COMPLETED)

    assert await coordinator.redrive(job.view, "classify", priority=Priority.BULK, force=True) is not None
    again = producer.jobs()[-1]
    for payload in (again, forced, again):
        state = await deliver(payload)
        assert (stage.runs, state.force_answered) == (2, (forced["forceId"], again["forceId"]))


@pytest.mark.asyncio
async def test_a_stage_state_counts_only_for_its_own_organization(provider: IGraphDBProvider) -> None:
    """A stage run again for copies starts from their organization's states: here it has none at first, then its own."""
    producer, registry = RecordingProducer(), StageRegistry()
    registry.register_external("embed")
    registry.register(ClassifyStage())
    states, policies = GraphStageStateStore(provider), []

    def policy_for(org_id: str) -> PipelinePolicy:
        policies.append(org_id)
        return DEFAULT_POLICY

    coordinator = Coordinator(registry, states, RecordingHeadlines(), producer, policy_for=policy_for, logger=_logger)
    vrid = str(uuid.uuid4())
    document = _document(vrid, status=ProgressStatus.COMPLETED, org=OTHER_ORG)
    document.update(id=f"{vrid}:rev-a:embed", stage="embed")
    assert await provider.stage_state_create(document)
    copy = Representative(record_id="copy-1", connector_id="conn-2")

    assert not await coordinator.has_seen_revision(vrid, "rev-a", org_id=ORG)
    outcome = await coordinator.redrive_for_followers(vrid, "rev-a", "classify", copy, org_id=ORG)
    assert (outcome, producer.jobs(), policies) == (FollowerRedrive.UNRECORDED, [], [])
    assert await states.get(f"{vrid}:rev-a:classify") is None

    assert await coordinator.has_seen_revision(vrid, "rev-a", org_id=OTHER_ORG)
    assert await coordinator.redrive_for_followers(vrid, "rev-a", "classify", copy, org_id=OTHER_ORG) is FollowerRedrive.CLAIMED
    assert (policies, [job["orgId"] for job in producer.jobs()]) == ([OTHER_ORG], [OTHER_ORG])

    # The classify state is the other organization's: a claim for this one leaves it as it is.
    claimed = await states.get(f"{vrid}:rev-a:classify")
    assert claimed is not None
    view = claimed.to_job().view.model_copy(update={"org_id": ORG})
    assert await provider.stage_state_compare_and_set(claimed.key, "QUEUED", "SKIPPED", {"updatedAtMs": 3})
    before = await states.get(claimed.key)
    assert await coordinator.redrive(view, "classify", priority=Priority.BULK, force=False) is None
    assert await states.get(claimed.key) == before
