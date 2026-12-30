"""Named-entity wiring: its own pipeline stage beside classification, never raises, gated
by the flag, safe on failure."""

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.models.blocks import BlocksContainer
from app.models.entities import EntityType
from app.modules.named_entities import extractor, stage
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.domain.models import (
    Mention,
    NamedEntity,
    NamedEntityExtraction,
)
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from app.services.base_client import ServiceUnavailableError
from app.utils.llm import LLMUnavailableError

_SECRET_NAME = "Zebulon Quartermaine"


def _record():
    return SimpleNamespace(id="rec-1", org_id="org-1", semantic_metadata=None)


def _extraction(status="COMPLETED") -> NamedEntityExtraction:
    entity = NamedEntity(
        kind=EntityKind.PERSON,
        display_name=_SECRET_NAME,
        norm_key="zebulon quartermaine",
        mentions=[Mention(block_index=0, char_start=0, char_end=20, surface=_SECRET_NAME, extractor="agent")],
    )
    return NamedEntityExtraction(strategy="agent", termination_reason="finish_ok", status=status, entities=[entity])


def _store():
    tx = MagicMock()
    tx.batch_update_nodes = AsyncMock()
    store = MagicMock()

    @asynccontextmanager
    async def transaction(explicit=None):
        yield tx

    store.transaction = transaction
    store.tx = tx
    return store


def _sink(graph=None) -> SinkOrchestrator:
    sink = SinkOrchestrator.__new__(SinkOrchestrator)
    sink.logger = logging.getLogger("test")
    sink.config_service = MagicMock()
    sink.graph_provider = graph or MagicMock()
    sink.graphdb = MagicMock()
    sink.entity_vector_store = None
    return sink


def _view_job(stage_name: str = "entities"):
    from app.modules.pipeline.models import Priority, StageJob
    from app.services.resource_governor.models import ParseTier

    return StageJob.model_validate({
        "stage": stage_name, "stage_version": 1, "org_id": "org-1", "virtual_record_id": "vr-1",
        "rev": "rev-a", "record_ids": ("rec-1",), "connector_id": "conn-1", "tier": ParseTier.LIGHT,
        "priority": Priority.BULK, "trigger": "embed", "text_digest": "t", "blocks_digest": "b",
        "text_chars": 10, "has_tables": False, "has_images": False,
    })


async def test_extraction_is_dispatched_beside_classification_not_after_it():
    """Named entities run in parallel with classification: both stages are dispatched the
    moment the record is searchable, and only classification owns extractionStatus."""
    from app.modules.pipeline.coordinator import Coordinator
    from app.modules.pipeline.models import HeadlineField, Priority
    from app.modules.pipeline.policy import DEFAULT_POLICY
    from app.modules.pipeline.registry import StageRegistry
    from app.modules.pipeline.stages.classify import ClassifyStage
    from app.modules.pipeline.stages.entities import EntitiesStage
    from tests.unit.modules.pipeline.fakes import (
        Clock,
        InMemoryStageStateStore,
        RecordingHeadlines,
        RecordingProducer,
    )

    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(ClassifyStage())
    registry.register(EntitiesStage())
    clock = Clock()
    headlines, producer = RecordingHeadlines(), RecordingProducer()
    coordinator = Coordinator(
        registry, InMemoryStageStateStore(clock), headlines, producer,  # type: ignore[arg-type]
        policy_for=lambda _org: DEFAULT_POLICY, logger=logging.getLogger("t"), clock_ms=clock,
    )

    published = await coordinator.on_external_done(
        "embed", _view_job("embed").view, priority=Priority.BULK, trigger="index"
    )

    assert sorted(job_id.rsplit(":", 1)[1] for job_id in published) == ["classify@1", "entities@1"]
    assert len(producer.jobs("pipeline.classify")) == 1
    assert len(producer.jobs("pipeline.entities")) == 1
    assert [write[1] for write in headlines.writes] == [HeadlineField.EXTRACTION]


class _SlowEntitiesIO:
    def __init__(self, unwound: list[bool]) -> None:
        self.unwound = unwound

    @property
    def policy(self):
        from app.modules.pipeline.policy import DEFAULT_POLICY

        return DEFAULT_POLICY

    @property
    def deadline(self):
        from app.modules.pipeline.stage import Deadline

        return Deadline(60)

    async def entities_config(self, job) -> dict:
        return {}

    async def current_record_ids(self, job) -> list[str]:
        return ["rec-1"]

    async def load_blocks(self, job):
        from app.models.blocks import BlocksContainer

        return BlocksContainer(blocks=[], block_groups=[])

    async def extract(self, job, blocks):
        try:
            await asyncio.sleep(10)
        finally:
            self.unwound.append(True)


async def test_an_extraction_past_its_budget_is_cancelled_and_finished_before_the_retry():
    """Awaited, not just cancelled: a task left pending is destroyed with a warning. The
    stage's budget is what cuts it short now; classification is not involved."""
    from app.modules.pipeline.coordinator import Coordinator
    from app.modules.pipeline.policy import DEFAULT_POLICY
    from app.modules.pipeline.registry import StageRegistry
    from app.modules.pipeline.stages.entities import EntitiesStage
    from app.modules.pipeline.worker import StageJobHandler, StageRetry
    from app.services.messaging.config import StreamMessage
    from tests.unit.modules.pipeline.fakes import (
        Clock,
        InMemoryStageStateStore,
        RecordingHeadlines,
        RecordingProducer,
    )

    class _Quick(EntitiesStage):
        budget_s = 0.05

    unwound: list[bool] = []
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_Quick())
    clock = Clock()
    states, headlines = InMemoryStageStateStore(clock), RecordingHeadlines()
    coordinator = Coordinator(
        registry, states, headlines, RecordingProducer(),  # type: ignore[arg-type]
        policy_for=lambda _org: DEFAULT_POLICY, logger=logging.getLogger("t"), clock_ms=clock,
    )
    handler = StageJobHandler(
        registry, states, headlines, coordinator, lambda job, deadline: _SlowEntitiesIO(unwound),
        logger=logging.getLogger("t"), clock_ms=clock,
    )
    message = StreamMessage(eventType="stageJob", payload=_view_job().model_dump(mode="json", by_alias=True))

    with pytest.raises(StageRetry):
        async for _event in handler(message):
            pass

    assert unwound == [True]
    assert headlines.writes == []


async def test_extraction_failure_returns_failed_and_does_not_raise(caplog):
    sink = _sink()
    ctx = SimpleNamespace(record=_record())
    with patch(
        "app.services.featureflag.platform_settings.is_named_entity_extraction_enabled",
        AsyncMock(return_value=True),
    ), patch.object(stage, "extract_named_entities", AsyncMock(side_effect=RuntimeError(_SECRET_NAME))):
        result = await sink.extract_named_entities(ctx)
    assert result.status == "FAILED"
    assert _SECRET_NAME not in caplog.text


async def test_a_provider_outage_behind_the_extraction_service_is_reported_as_unavailable() -> None:
    """The service's 424 reaches the stage as every window unavailable, so the stage pauses on it (and counts the sends
    the service made) instead of retrying the document as a model failure."""
    from app.modules.pipeline.stages.entities import _provider_down
    from app.utils.llm import LLMUnavailableError

    sink = _sink()
    with patch(
        "app.services.featureflag.platform_settings.is_named_entity_extraction_enabled",
        AsyncMock(return_value=True),
    ), patch.object(stage, "extract_named_entities", AsyncMock(side_effect=LLMUnavailableError("provider down"))):
        result = await sink.extract_named_entities(SimpleNamespace(record=_record()))
    assert result.status == "FAILED"
    assert _provider_down(result)


@pytest.mark.parametrize(
    ("raised", "sent", "retry_after"),
    [
        (LLMUnavailableError("down", retry_after=120.0), True, 120.0),
        (ServiceUnavailableError("circuit open", delivered=False), False, None),
        (ServiceUnavailableError("503", delivered=True), True, None),
    ],
    ids=["provider-down", "service-unreachable", "service-5xx"],
)
async def test_the_extraction_carries_what_the_stage_needs_to_pause(raised, sent, retry_after) -> None:
    """A service that was never reached has sent nothing (the pause is not a send against the budget); the provider's
    retry-after survives to the stage's pause."""
    from app.modules.pipeline.models import StageResult

    sink = _sink()
    with patch(
        "app.services.featureflag.platform_settings.is_named_entity_extraction_enabled",
        AsyncMock(return_value=True),
    ), patch.object(stage, "extract_named_entities", AsyncMock(side_effect=raised)):
        result = await sink.extract_named_entities(SimpleNamespace(record=_record()))
    paused = StageResult.paused_for(result.pause_cause, "down")
    assert (paused.sent, paused.retry_after_s) == (sent, retry_after)


@pytest.mark.parametrize("config", [{"budgets": {"max_turns": "lots"}}, {"tz": 7}])
async def test_a_malformed_config_blob_runs_with_the_defaults(config):
    sink = _sink()
    sink.config_service.get_config = AsyncMock(return_value=config)
    record = SimpleNamespace(
        **vars(_record()),
        record_name="Doc",
        record_type=SimpleNamespace(value="FILE"),
        block_containers=SimpleNamespace(blocks=[object()]),
    )
    with patch(
        "app.services.featureflag.platform_settings.is_named_entity_extraction_enabled",
        AsyncMock(return_value=True),
    ), patch.object(extractor, "indexing_llm", AsyncMock(side_effect=RuntimeError("no model"))):
        result = await sink.extract_named_entities(SimpleNamespace(record=record))
    assert (result.status, result.termination_reason) == ("SKIPPED", "empty")


async def test_a_flag_off_clear_failure_does_not_fail_the_record(caplog):
    graph = MagicMock(get_named_entities_for_record=AsyncMock(side_effect=RuntimeError(f"down {_SECRET_NAME}")))
    sink = _sink(graph)
    with patch(
        "app.services.featureflag.platform_settings.is_named_entity_extraction_enabled",
        AsyncMock(return_value=False),
    ):
        await sink.persist_named_entities(SimpleNamespace(record=_record()), _extraction())
    assert "Named-entity persist failed for record rec-1: RuntimeError" in caplog.text
    assert _SECRET_NAME not in caplog.text


async def test_flag_off_clears_only_records_that_had_entities():
    store = _store()
    graph = MagicMock(
        get_named_entities_for_record=AsyncMock(return_value=[]),
        replace_named_entity_values=AsyncMock(),
        clear_named_entity_persist_retry=AsyncMock(return_value=True),
    )
    ctx = SimpleNamespace(record=_record())
    await stage.persist_named_entities(ctx, _extraction(), graph_provider=graph, graph_data_store=store, enabled=False)
    store.tx.batch_update_nodes.assert_not_awaited()
    graph.replace_named_entity_values.assert_not_awaited()

    graph.get_named_entities_for_record = AsyncMock(return_value=[{"id": "e1"}])
    with patch("app.modules.named_entities.graph_writer.EdgeReconciler") as reconciler:
        reconciler.return_value.reconcile = AsyncMock()
        await stage.persist_named_entities(ctx, _extraction(), graph_provider=graph, graph_data_store=store, enabled=False)
    assert reconciler.return_value.reconcile.await_args.kwargs["new_tos"] == {}
    graph.replace_named_entity_values.assert_awaited_once_with("rec-1", [], store.tx.txn)
    store.tx.batch_update_nodes.assert_not_awaited()


async def test_failed_extraction_keeps_previous_edges():
    store = _store()
    graph = MagicMock()
    ctx = SimpleNamespace(record=_record())
    with patch("app.modules.named_entities.graph_writer.EdgeReconciler") as reconciler:
        await stage.persist_named_entities(
            ctx, _extraction("FAILED"), graph_provider=graph, graph_data_store=store, enabled=True,
        )
    reconciler.assert_not_called()
    assert graph.mock_calls == []
    store.tx.batch_update_nodes.assert_not_awaited()


def _llm_outage() -> NamedEntityExtraction:
    entity = NamedEntity(
        kind=EntityKind.DATE,
        display_name="2025-07-01",
        norm_key="2025-07-01",
        mentions=[Mention(block_index=0, char_start=0, char_end=10, surface="2025-07-01", extractor="value")],
    )
    return NamedEntityExtraction(
        strategy="deterministic", termination_reason="llm_error", status="PARTIAL", entities=[entity]
    )


async def test_an_llm_outage_keeps_the_entities_of_the_last_good_run():
    graph = MagicMock(get_named_entities_for_record=AsyncMock(return_value=[{"id": "acme"}]))
    store = _store()
    with patch("app.modules.named_entities.graph_writer.EdgeReconciler") as reconciler:
        await stage.persist_named_entities(
            SimpleNamespace(record=_record()), _llm_outage(),
            graph_provider=graph, graph_data_store=store, enabled=True,
        )
    reconciler.assert_not_called()
    graph.create_named_entities_if_absent.assert_not_called()
    store.tx.batch_update_nodes.assert_not_awaited()


async def test_an_agent_that_gave_up_with_nothing_keeps_the_last_good_entities():
    gave_up = _llm_outage().model_copy(update={"termination_reason": "no_progress", "strategy": "agent"})
    graph = MagicMock(get_named_entities_for_record=AsyncMock(return_value=[{"id": "acme"}]))
    with patch("app.modules.named_entities.graph_writer.EdgeReconciler") as reconciler:
        await stage.persist_named_entities(
            SimpleNamespace(record=_record()), gave_up, graph_provider=graph, graph_data_store=_store(), enabled=True,
        )
    reconciler.assert_not_called()
    graph.create_named_entities_if_absent.assert_not_called()


async def test_an_llm_outage_on_a_record_with_no_entities_writes_the_deterministic_ones():
    graph = MagicMock(
        get_named_entities_for_record=AsyncMock(return_value=[]),
        find_named_entities=AsyncMock(return_value=[]),
        create_named_entities_if_absent=AsyncMock(),
        replace_named_entity_values=AsyncMock(),
        clear_named_entity_persist_retry=AsyncMock(return_value=True),
    )
    with patch("app.modules.named_entities.graph_writer.EdgeReconciler") as reconciler:
        reconciler.return_value.reconcile = AsyncMock()
        await stage.persist_named_entities(
            SimpleNamespace(record=_record()), _llm_outage(),
            graph_provider=graph, graph_data_store=_store(), enabled=True,
        )
    record_id, values, _transaction = graph.replace_named_entity_values.await_args.args
    assert (record_id, [value["kind"] for value in values]) == ("rec-1", ["date"])


async def test_a_persist_failure_is_logged_as_failed_with_counts_only(caplog):
    caplog.set_level(logging.INFO)
    graph = MagicMock(
        find_named_entities=AsyncMock(return_value=[]),
        create_named_entities_if_absent=AsyncMock(side_effect=RuntimeError(f"bind {_SECRET_NAME}")),
    )
    ctx = SimpleNamespace(record=_record())
    outcome = await stage.persist_named_entities(
        ctx, _extraction(), graph_provider=graph, graph_data_store=_store(), enabled=True,
    )
    assert outcome == "failed"
    assert "named_entities record=rec-1 outcome=failed" in caplog.text
    assert _SECRET_NAME not in caplog.text


async def test_a_lookup_that_cannot_run_writes_nothing_and_fails_the_persist(caplog, monkeypatch) -> None:
    monkeypatch.setattr("app.modules.entity_resolution.lookup.LOOKUP_RETRY_DELAY_SECONDS", 0.0)
    caplog.set_level(logging.INFO)
    graph = MagicMock(
        find_named_entities=AsyncMock(side_effect=TimeoutError(f"bind {_SECRET_NAME}")),
        create_named_entities_if_absent=AsyncMock(),
    )
    outcome = await stage.persist_named_entities(
        SimpleNamespace(record=_record()), _extraction(),
        graph_provider=graph, graph_data_store=_store(), enabled=True,
    )
    assert outcome == "failed"
    assert graph.find_named_entities.await_count == 2
    graph.create_named_entities_if_absent.assert_not_awaited()
    assert _SECRET_NAME not in caplog.text


async def test_a_lookup_that_cannot_run_is_queued_and_the_retry_links_the_survivor(monkeypatch) -> None:
    """The first write defers instead of linking the merged-away node; the
    retry, once the graph answers, links the node it was merged into."""
    monkeypatch.setattr("app.modules.entity_resolution.lookup.LOOKUP_RETRY_DELAY_SECONDS", 0.0)
    from app.modules.named_entities.keys import named_entity_key

    own = named_entity_key("org-1", "person", "zebulon quartermaine")
    merged_row = {"normKey": "zebulon quartermaine", "_key": own, "mergedInto": "survivor"}
    graph = MagicMock(
        find_named_entities=AsyncMock(side_effect=[TimeoutError(), TimeoutError(), [merged_row]]),
        resolve_named_entity_redirects=AsyncMock(return_value={own: "survivor"}),
        schedule_named_entity_persist_retry=AsyncMock(return_value=1),
    )
    sink = _sink(graph)
    sink.graphdb = MagicMock(graph_data_store=_store())
    write = AsyncMock(return_value=[])
    with patch.object(stage.NamedEntityGraphWriter, "write", write), \
            patch("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled", AsyncMock(return_value=True)):
        ctx = SimpleNamespace(record=_record())
        assert await sink.persist_named_entities(ctx, _extraction()) == "failed"
        write.assert_not_awaited()
        graph.schedule_named_entity_persist_retry.assert_awaited_once_with("org-1", "rec-1", "persist_failed", 0)

        assert await sink.persist_named_entities(ctx, _extraction(), retry_due=100, retry_attempts=1) == "written"
    (_org_id, _record_id, resolved), kwargs = write.await_args
    assert [(item.graph_key, item.merged_into) for item in resolved] == [("survivor", "survivor")]
    assert kwargs == {"retry_due": 100, "connector_id": None, "record_group_id": None, "text": None}


@pytest.mark.parametrize(("read", "stored", "outcome"), [
    ("text-1", {"externalRevisionId": "text-1", "indexedRevisionId": "text-1"}, "written"),
    ("text-1", {"externalRevisionId": "text-2", "indexedRevisionId": "text-1"}, "superseded"),
    ("text-2", {"externalRevisionId": "text-2", "indexedRevisionId": "text-1"}, "superseded"),
    (None, {"externalRevisionId": "text-1", "indexedRevisionId": "text-1"}, "superseded"),
], ids=["the text it read", "replaced since", "replaced, the new one not indexed", "text not known"])
async def test_a_retry_writes_a_pushed_items_names_only_for_the_text_they_were_read_from(read, stored, outcome) -> None:
    graph = MagicMock(
        find_named_entities=AsyncMock(return_value=[]),
        resolve_named_entity_redirects=AsyncMock(return_value={}),
        clear_named_entity_persist_retry=AsyncMock(return_value=True),
        create_named_entities_if_absent=AsyncMock(return_value=[]),
        add_named_entity_aliases=AsyncMock(),
        replace_named_entity_values=AsyncMock(),
        is_named_entity_write_retryable=MagicMock(return_value=False),
        schedule_named_entity_persist_retry=AsyncMock(),
        schedule_named_entity_reextract=AsyncMock(),
    )
    sink, store = _sink(graph), _store()
    store.tx.lock_nodes = AsyncMock()
    store.tx.get_record_by_key = AsyncMock(return_value={"connectorName": Connectors.CUSTOM_SOURCE.value, **stored})
    sink.graphdb = MagicMock(graph_data_store=store)
    record = SimpleNamespace(**vars(_record()), connector_name=Connectors.CUSTOM_SOURCE, external_revision_id=read)
    with patch("app.modules.named_entities.graph_writer.EdgeReconciler.reconcile", AsyncMock()) as link, \
            patch.object(sink, "_apply_content_dates", AsyncMock()), \
            patch("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled", AsyncMock(return_value=True)):
        ended = await sink.persist_named_entities(SimpleNamespace(record=record), _extraction(), retry_due=100, retry_attempts=1)

    assert ended == outcome
    assert (link.await_count, graph.replace_named_entity_values.await_count) == ((1, 1) if outcome == "written" else (0, 0))
    graph.schedule_named_entity_persist_retry.assert_not_awaited()


async def test_duplicate_sync_projects_named_entities_but_not_pii_merged_or_foreign_rows() -> None:
    graph = MagicMock(
        get_taxonomy_entities_for_record=AsyncMock(return_value=[]),
        get_named_entities_for_record=AsyncMock(return_value=[
            {"id": "n1", "kind": "organization", "name": "Acme", "orgId": "org-1"},
            {"id": "n2", "kind": "email", "name": "a@b.co", "orgId": "org-1"},
            {"id": "n3", "kind": "organization", "name": "Other", "orgId": "org-2"},
            # Merged into n1: a point here would bring back the alias the merge retired.
            {"id": "n4", "kind": "organization", "name": "Old Acme", "orgId": "org-1", "mergedInto": "n1"},
        ]),
        get_record_group_by_id=AsyncMock(return_value=None),
    )
    sink = _sink(graph)
    sink.entity_vector_store = MagicMock(
        upsert_entities_batch=AsyncMock(),
        replace_entities_batch=AsyncMock(),
        upsert_entities_membership=AsyncMock(),
    )
    await sink.sync_entities_for_duplicate({"_key": "dup-1", "orgId": "org-1"})
    projected = [
        entity
        for call in sink.entity_vector_store.mock_calls
        for arg in call.args
        if isinstance(arg, list)
        for entity in arg
        if getattr(entity, "entity_type", None) is EntityType.NAMED_ENTITY
    ]
    assert [(entity.entity_id, entity.kind) for entity in projected] == [("n1", "organization")]


def test_no_module_writes_entity_extraction_status():
    """The records schema gains this field in this release. A build without it
    reapplies its strict schema on start and then rejects every update to a record
    that carries the field, so its first writer ships a release after the schema.
    Only the schema may name it: extraction status lives in the record's blob."""
    import pathlib

    import app

    root = pathlib.Path(app.__file__).parent
    allowed = {pathlib.Path("schema/arango/documents.py")}
    writers = {
        path.relative_to(root)
        for path in root.rglob("*.py")
        if "entityExtractionStatus" in path.read_text(encoding="utf-8")
    }
    assert writers == allowed


async def test_an_extraction_never_touches_the_stored_record() -> None:
    """The extraction is kept as the stage's output; the stored record stays classification's
    alone, and still reads as unclassified to the classify stage."""
    from app.events.processor import convert_record_dict_to_record
    from app.modules.pipeline.leases import RecordLeases
    from app.modules.pipeline.policy import DEFAULT_POLICY
    from app.modules.pipeline.stage import Deadline
    from app.modules.pipeline.stages.classify_io import GraphClassifyIO
    from app.modules.pipeline.stages.entities_io import GraphEntitiesIO

    stored = {"block_containers": {"blocks": [], "block_groups": []}, "semantic_metadata": None}

    async def get(_vrid, _org):
        return dict(stored)

    async def save(_org, _record, _vrid, metadata):
        stored["semantic_metadata"] = metadata

    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={
        "_key": "rec-1", "orgId": "org-1", "contentRev": "rev-a", "recordName": "a.txt",
        "externalRecordId": "x", "connectorId": "conn-1", "mimeType": "text/plain",
    })
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=["rec-1"])
    blob = MagicMock(get_record_from_storage=AsyncMock(side_effect=get), save_semantic_metadata=AsyncMock(side_effect=save))
    sink = MagicMock(persist_named_entities=AsyncMock(return_value="written"))
    common = {
        "policy": DEFAULT_POLICY, "graph": graph, "blob_storage": blob, "sink": sink, "config_service": MagicMock(),
        "record_from_document": convert_record_dict_to_record, "record_leases": RecordLeases(),
    }

    io = GraphEntitiesIO(_view_job(), Deadline(30), **common)
    await io.current_record_ids(_view_job())
    blocks = BlocksContainer(blocks=[], block_groups=[])
    assert await io.save(_view_job(), ["rec-1"], _extraction(), blocks) == "written"
    # The persist also dates a knowledge-base upload by its text, so it gets the blocks.
    assert sink.persist_named_entities.await_args.args[0].record.block_containers is blocks

    blob.save_semantic_metadata.assert_not_awaited()
    assert stored["semantic_metadata"] is None
    sink.persist_named_entities.assert_awaited_once()
    classify_io = GraphClassifyIO(_view_job("classify"), Deadline(30), classifier=AsyncMock(), **common)
    assert not await classify_io.stored_metadata_present(_view_job("classify"))


def _reproject_ctx(legacy: object) -> SimpleNamespace:
    return SimpleNamespace(
        record=SimpleNamespace(
            virtual_record_id="vr-1",
            semantic_metadata=SimpleNamespace(named_entities=legacy) if legacy is not None else None,
        )
    )


async def test_the_kept_extraction_is_written_again_without_a_model() -> None:
    graph = MagicMock()
    graph.stage_state_get = AsyncMock(return_value={"status": "COMPLETED", "output": _extraction().model_dump_json()})
    sink = _sink(graph)
    sink.persist_named_entities = AsyncMock(return_value="written")

    assert await sink.reproject_named_entities(_reproject_ctx(None), content_rev="rev-a") == "written"

    graph.stage_state_get.assert_awaited_once_with("vr-1:rev-a:entities")
    (_, extraction), _ = sink.persist_named_entities.await_args
    assert [entity.display_name for entity in extraction.entities] == [_SECRET_NAME]


async def test_a_revision_the_stage_kept_nothing_for_reprojects_nothing() -> None:
    """Skipped or turned off: the legacy section may hold an older revision's entities."""
    graph = MagicMock()
    graph.stage_state_get = AsyncMock(return_value={"status": "SKIPPED", "output": None})
    sink = _sink(graph)
    sink.persist_named_entities = AsyncMock()

    legacy = _extraction().model_dump(mode="json")
    assert await sink.reproject_named_entities(_reproject_ctx(legacy), content_rev="rev-a") is None
    sink.persist_named_entities.assert_not_awaited()


async def test_a_record_from_before_the_stage_reprojects_its_legacy_section() -> None:
    graph = MagicMock()
    graph.stage_state_get = AsyncMock(return_value=None)
    sink = _sink(graph)
    sink.persist_named_entities = AsyncMock(return_value="written")

    legacy = _extraction().model_dump(mode="json")
    assert await sink.reproject_named_entities(_reproject_ctx(legacy), content_rev="rev-a") == "written"
    assert await sink.reproject_named_entities(_reproject_ctx(None), content_rev="rev-a") is None
    # No revision (never indexed by a build with stages): only the legacy section is read.
    graph.stage_state_get.reset_mock()
    assert await sink.reproject_named_entities(_reproject_ctx(legacy), content_rev=None) == "written"
    graph.stage_state_get.assert_not_awaited()


async def test_an_extraction_records_what_it_was_normalized_against():
    from app.modules.named_entities.extractor import (
        NamedEntityExtractor,
        NamedEntityRequest,
    )
    from app.modules.named_entities.keys import KEY_SCHEME

    extraction = await NamedEntityExtractor().extract(NamedEntityRequest(
        blocks=[SimpleNamespace(index=0, id="b", type="text", data="Pay $1,250 next week")],
        org_id="org", reference_time_ms=1791546544639, tz="Europe/Berlin",
        enabled=frozenset({EntityKind.CURRENCY, EntityKind.DATE_RANGE}),
    ))
    assert (extraction.reference_time_ms, extraction.tz, extraction.key_scheme) == (1791546544639, "Europe/Berlin", KEY_SCHEME)


@pytest.mark.parametrize(("stage_outcome", "retried"), [("written", False), ("kept", False), ("failed", True)])
async def test_a_failed_persist_is_queued_for_retry_and_never_fails_indexing(stage_outcome, retried):
    graph = MagicMock(schedule_named_entity_persist_retry=AsyncMock(return_value=1))
    sink = _sink(graph)
    with patch.object(stage, "persist_named_entities", AsyncMock(return_value=stage_outcome)), \
            patch("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled", AsyncMock(return_value=True)):
        assert await sink.persist_named_entities(SimpleNamespace(record=_record()), _extraction()) == stage_outcome
    if retried:
        graph.schedule_named_entity_persist_retry.assert_awaited_once_with("org-1", "rec-1", "persist_failed", 0)
    else:
        graph.schedule_named_entity_persist_retry.assert_not_awaited()


@pytest.mark.parametrize(("stage_outcome", "dated"), [("written", True), ("failed", True), ("superseded", False)])
async def test_a_superseded_persist_leaves_the_dates_to_the_newer_write(stage_outcome: str, dated: bool) -> None:
    sink = _sink(MagicMock(schedule_named_entity_persist_retry=AsyncMock(return_value=1)))
    with patch.object(stage, "persist_named_entities", AsyncMock(return_value=stage_outcome)), \
            patch("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled", AsyncMock(return_value=True)), \
            patch.object(SinkOrchestrator, "_apply_content_dates", AsyncMock()) as apply_dates:
        await sink.persist_named_entities(SimpleNamespace(record=_record()), _extraction())
    assert apply_dates.await_count == (1 if dated else 0)


async def test_a_retry_that_cannot_be_recorded_still_does_not_raise():
    graph = MagicMock(schedule_named_entity_persist_retry=AsyncMock(side_effect=RuntimeError("graph down")))
    sink = _sink(graph)
    with patch("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled",
               AsyncMock(side_effect=TimeoutError())):
        assert await sink.persist_named_entities(SimpleNamespace(record=_record()), _extraction()) == "failed"
    graph.schedule_named_entity_persist_retry.assert_awaited_once_with("org-1", "rec-1", "TimeoutError", 0)


async def test_a_retry_that_fails_again_keeps_its_count() -> None:
    """Its marker may already be gone (a committed claim), so the count is carried."""
    graph = MagicMock(schedule_named_entity_persist_retry=AsyncMock(return_value=4))
    sink = _sink(graph)
    with patch.object(stage, "persist_named_entities", AsyncMock(return_value="failed")), \
            patch("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled", AsyncMock(return_value=True)):
        await sink.persist_named_entities(SimpleNamespace(record=_record()), _extraction(), retry_due=100, retry_attempts=3)
    graph.schedule_named_entity_persist_retry.assert_awaited_once_with("org-1", "rec-1", "persist_failed", 3)



async def test_writing_a_kept_extraction_again_folds_its_short_forms_and_learns_them() -> None:
    # Stored before "Hospitality" was a designator: the short form is its own entity.
    def org(name: str, block: int) -> NamedEntity:
        return NamedEntity(
            kind=EntityKind.ORGANIZATION, display_name=name, norm_key=f"name:organization:{name.casefold()}",
            mentions=[Mention(block_index=block, char_start=0, char_end=len(name), surface=name, extractor="agent")],
        )

    kept = NamedEntityExtraction(
        strategy="agent", termination_reason="finish_ok", status="COMPLETED",
        entities=[org("Pinecrest Hospitality", 0), org("Pinecrest", 1)],
    )
    graph = MagicMock(
        get_named_entities_for_record=AsyncMock(return_value=[]),
        find_named_entities=AsyncMock(return_value=[]),
        create_named_entities_if_absent=AsyncMock(),
        add_named_entity_aliases=AsyncMock(),
        replace_named_entity_values=AsyncMock(),
        clear_named_entity_persist_retry=AsyncMock(return_value=True),
    )
    with patch("app.modules.named_entities.graph_writer.EdgeReconciler") as reconciler:
        reconciler.return_value.reconcile = AsyncMock()
        assert await stage.persist_named_entities(
            SimpleNamespace(record=_record()), kept, graph_provider=graph, graph_data_store=_store(), enabled=True,
        ) == "written"

    (docs,) = graph.create_named_entities_if_absent.await_args.args
    assert [doc["name"] for doc in docs] == ["Pinecrest Hospitality"]
    _org, kind, _key, displays, keys = graph.add_named_entity_aliases.await_args.args
    assert (kind, displays, keys) == ("organization", ["Pinecrest"], ["name:organization:pinecrest"])
    # The stored extraction itself is left as it was.
    assert [e.display_name for e in kept.entities] == ["Pinecrest Hospitality", "Pinecrest"]


async def test_a_year_less_date_is_written_in_the_year_nearest_the_records_creation() -> None:
    from app.modules.named_entities.merge import entity_identity
    from app.modules.named_entities.normalizers.dates import NormalizationContext

    display, key, value = entity_identity(EntityKind.DATE, "Sep 10", NormalizationContext())
    year_less = NamedEntity(
        kind=EntityKind.DATE, display_name=display, norm_key=key, value=value,
        mentions=[Mention(block_index=0, char_start=0, char_end=6, surface="Sep 10", extractor="value")],
    )
    kept = NamedEntityExtraction(strategy="agent", termination_reason="finish_ok", status="COMPLETED", entities=[year_less])
    record = SimpleNamespace(**vars(_record()), source_created_at=1_759_320_000_000, connector_name="CONFLUENCE", origin="CONNECTOR")
    graph = MagicMock(
        get_named_entities_for_record=AsyncMock(return_value=[]),
        find_named_entities=AsyncMock(return_value=[]),
        create_named_entities_if_absent=AsyncMock(),
        replace_named_entity_values=AsyncMock(),
        clear_named_entity_persist_retry=AsyncMock(return_value=True),
    )
    with patch("app.modules.named_entities.graph_writer.EdgeReconciler") as reconciler:
        reconciler.return_value.reconcile = AsyncMock()
        await stage.persist_named_entities(
            SimpleNamespace(record=record), kept, graph_provider=graph, graph_data_store=_store(), enabled=True,
        )

    _record_id, values, _ = graph.replace_named_entity_values.await_args.args
    # Created 2025-10-01: September 10 is 2025, and now has a start a date query can match.
    assert [(v["timex"], v["startMs"] is not None) for v in values] == [("2025-09-10", True)]
    assert kept.entities[0].value.ambiguous


async def _persist_with_vector_store(upsert, monkeypatch) -> str:
    monkeypatch.setattr("app.modules.entity_resolution.lookup.LOOKUP_RETRY_DELAY_SECONDS", 0.0)
    graph = MagicMock(
        find_named_entities=AsyncMock(return_value=[]),
        resolve_named_entity_redirects=AsyncMock(return_value={}),
        schedule_named_entity_persist_retry=AsyncMock(return_value=1),
    )
    with patch.object(stage.NamedEntityGraphWriter, "write", AsyncMock(return_value=[object()])):
        return await stage.persist_named_entities(
            SimpleNamespace(record=_record()), _extraction(), graph_provider=graph, graph_data_store=_store(), enabled=True,
            entity_vector_store=SimpleNamespace(upsert_entities_batch=upsert),
        )


async def test_entity_points_that_were_not_written_make_the_persist_a_failure_for_the_caller_to_retry(monkeypatch) -> None:
    from app.modules.transformers.entity_vectorstore import EntityWriteOutcome

    assert await _persist_with_vector_store(AsyncMock(return_value=EntityWriteOutcome(failed=1)), monkeypatch) == "failed"
    assert await _persist_with_vector_store(AsyncMock(return_value=EntityWriteOutcome(written=1)), monkeypatch) == "written"


async def test_an_entity_write_that_could_not_be_confirmed_is_a_failure_for_the_caller_to_retry(monkeypatch) -> None:
    from app.services.vector_db.precision_guard import PrecisionUnreadable

    upsert = AsyncMock(side_effect=PrecisionUnreadable("pin unreadable"))
    assert await _persist_with_vector_store(upsert, monkeypatch) == "failed"
