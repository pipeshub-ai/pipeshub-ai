"""the duplicate-copy enrichment: a copy attached while its twin sits between the indexed write and the stage hand-off.

``IndexingPipeline`` writes the twin ``indexingStatus=COMPLETED`` (``_index``) and only then calls
``stage_ingress.on_indexed``, which records ``embed`` for the revision (``has_seen_revision`` becomes true). In that window
(milliseconds normally; up to ``STRANDED_RECORD_REPUBLISH_AFTER_SECONDS`` when the indexer dies between the two, see
``StageIngress.handoff_lost``) the twin is indexed, ``extractionStatus=QUEUED``, has a ``contentRev`` and no stage state.

The e2e world's "attached" twins are seeded in exactly that state. The probe wires the inline settle
(``EventProcessor.settle_owed_copy = FollowerSweep.settle_copy``, as ``containers/utils/utils.py`` does), attaches the copies
with the real ``_check_duplicate_by_md5``, then lets the twin's hand-off and stages finish (embed recorded, classify and
entities COMPLETED with outputs, the terminal follower jobs delivered, three sweep passes).

Expected (slice D3): every copy ends with the twin's classification (COMPLETED, the twin's output written to it).
Variant ``sweep``: no inline settle; the sweep visits the copy at its due time while the hand-off is still lost (indexer
crashed), then the hand-off happens.

Neo4j and ArangoDB (the PostgreSQL leg is the store-level pair in graph_db/postgres/test_duplicate_promotion_before_enrichment.py).
"""
from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.followers import (
    FollowerEnrichment,
    FollowerJobHandler,
    FollowerPublisher,
    FollowerSweep,
    RepresentativePicker,
)
from app.modules.pipeline.ingress import EMBED
from app.modules.pipeline.models import FollowerJob
from app.modules.pipeline.policy import DEFAULT_POLICY
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.state import GraphStageStateStore
from app.services.graph_db.interface.graph_db_provider import (
    CLASSIFY_OWED_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration import test_duplicate_searchable_while_classifying_e2e as e2e
from tests.integration.test_duplicate_searchable_while_classifying_e2e import (  # noqa: F401 - the world fixtures
    named_entities_on,
    world,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("dup-handoff")
COMPLETED = ProgressStatus.COMPLETED.value


class _Broker:
    def __init__(self) -> None:
        self.queue: list[dict] = []

    async def send_event(self, topic: str, event_type: str, payload: dict, key: str | None = None) -> bool:
        self.queue.append(payload)
        return True


@pytest.mark.parametrize("path", ["inline", "sweep"])
async def test_a_copy_attached_before_its_twins_handoff_gets_the_twins_classification(world: e2e._World, path: str) -> None:  # noqa: F811
    g = world.graph
    states = GraphStageStateStore(g)
    registry = StageRegistry()
    registry.register_external(EMBED)
    broker = _Broker()
    coordinator = Coordinator(registry, states, MagicMock(), broker, policy_for=lambda _o: DEFAULT_POLICY, logger=logger)  # type: ignore[arg-type]
    io = e2e._RecordingIO()
    clock = [get_epoch_timestamp_in_ms()]
    enrichment = FollowerEnrichment(g, states, lambda _j: io, logger=logger, clock_ms=lambda: clock[0])  # type: ignore[arg-type]
    publisher = FollowerPublisher(broker, states, logger=logger)  # type: ignore[arg-type]
    handler = FollowerJobHandler(g, states, enrichment, publisher, coordinator, RepresentativePicker(), logger=logger)
    sweep = FollowerSweep(g, states, enrichment, coordinator, RepresentativePicker(), logger=logger, clock_ms=lambda: clock[0])
    processor = e2e._processor(world)
    if path == "inline":
        processor.settle_owed_copy = sweep.settle_copy
    attached = [f for n, f in world.files.items() if n.startswith("attached")]

    with for_org(world.org_id, job="dup-handoff"):
        # 1. The twin is indexed (COMPLETED, extraction QUEUED, no stage state): the copy attaches.
        for f in attached:
            doc = await g.get_document(f.copy_id, CollectionNames.RECORDS.value)
            assert (await processor._check_duplicate_by_md5(f.content, dict(doc))).skip_indexing is True
        if path == "sweep":
            # The hand-off was lost (indexer died after the indexed write); the copy's due time passes first.
            clock[0] = get_epoch_timestamp_in_ms() + DUPLICATE_RECONCILE_GRACE_MS + 1
            _ = await sweep.run_org(world.org_id)
        after_attach = {}
        for f in attached:
            copy = await g.get_document(f.copy_id, CollectionNames.RECORDS.value)
            after_attach[f.copy_id] = (copy.get("extractionStatus"), copy.get("reason"), copy.get(CLASSIFY_OWED_FIELD))
        # 2. The twin's hand-off and its stages finish: embed recorded, classify/entities COMPLETED, followers delivered.
        for f in attached:
            embed = e2e._state(world, f, EMBED, "").model_copy(update={"followers_due": False, "output": None})
            assert await states.create_if_absent(embed)
            for stage, output in (("classify", '{"summary": "%s", "resolutionSnapshot": {"entries": []}}' % f.vrid),
                                  ("entities", '{"mentionSnapshot": {"nodes": [], "values": []}}')):
                assert await states.create_if_absent(e2e._state(world, f, stage, output))
                await handler.handle(FollowerJob(org_id=world.org_id, virtual_record_id=f.vrid, rev=f.rev, stage=stage,
                                                 row=True, attempt=1))
            assert await g.update_node(f.twin_id, CollectionNames.RECORDS.value, {"extractionStatus": COMPLETED})
        for _ in range(3):
            clock[0] += DUPLICATE_RECONCILE_GRACE_MS + 1
            _ = await sweep.run_org(world.org_id)

    wrong = []
    for f in attached:
        copy = await g.get_document(f.copy_id, CollectionNames.RECORDS.value)
        if copy.get("extractionStatus") != COMPLETED or f.copy_id not in io.classified:
            wrong.append((f.copy_id, after_attach[f.copy_id], copy.get("extractionStatus"), copy.get("reason"),
                          f.copy_id in io.classified))
    print(f"path={path} wrong={len(wrong)}/{len(attached)} sample={wrong[:2]}")
    assert not wrong, f"{len(wrong)}/{len(attached)} copies never got the twin's classification: {wrong[:2]}"
