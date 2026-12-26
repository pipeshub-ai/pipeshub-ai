"""the duplicate-copy enrichment: a copy of a twin indexed before the stage runtime existed (no stage state recorded for its revision)
must still end with a final extraction status and no owed marker (the 'content the stage runtime never recorded' rule of docs/indexing-service.md;
extraction final on every copy).

Real Neo4j / ArangoDB, the real attach (`_check_duplicate_by_md5`) and promotion (`QueuedCopies.release`), the real
`FollowerSweep` over the real `GraphStageStateStore`, the real `Coordinator.has_seen_revision` semantics (no state
recorded for a legacy revision). Two shapes:
  * legacy twin WITH a contentRev (attach + promotion);
  * legacy twin WITHOUT a contentRev (promotion): the copy owes, but carries no revision.
"""
from __future__ import annotations

import logging

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org
from app.modules.pipeline.followers import (
    FollowerEnrichment,
    FollowerSweep,
    RepresentativePicker,
)
from app.modules.pipeline.state import GraphStageStateStore
from app.services.graph_db.interface.graph_db_provider import (
    CLASSIFY_OWED_DUE_AT_FIELD,
    CLASSIFY_OWED_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
)
from tests.integration import test_duplicate_searchable_while_classifying_e2e as e2e  # noqa: TC001
from tests.integration.test_duplicate_searchable_while_classifying_e2e import (  # noqa: F401
    _attach_and_promote,
    named_entities_on,
    world,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("dup-legacy")
COMPLETED = ProgressStatus.COMPLETED.value


class _Redriver:
    """What Coordinator does for a revision the runtime never recorded: has_seen False, nothing to redrive."""

    def __init__(self, states: GraphStageStateStore) -> None:
        self.states = states
        self.calls = 0

    async def has_seen_revision(self, vrid: str, rev: str, *, org_id: str | None = None) -> bool:
        return bool(await self.states.get_many(vrid, rev))

    async def redrive_for_followers(self, *a: object, **k: object) -> None:  # pragma: no cover - never reached
        self.calls += 1
        raise AssertionError("no state recorded: nothing to redrive")


async def _legacy(world: e2e._World, *, keep_rev: bool) -> None:  # noqa: F811
    for f in world.files.values():
        fields = {"extractionStatus": COMPLETED}
        if not keep_rev:
            fields["contentRev"] = None
        assert await world.graph.update_node(f.twin_id, CollectionNames.RECORDS.value, fields)


@pytest.mark.parametrize("keep_rev", [True, False], ids=["twin-has-rev", "twin-no-rev"])
async def test_copies_of_a_legacy_twin_end_final_and_unowed(world: e2e._World, keep_rev: bool) -> None:  # noqa: F811
    await _legacy(world, keep_rev=keep_rev)
    await _attach_and_promote(world)
    # The promotion helper leaves a promoted twin's enrichment QUEUED (pending: copies wait for it, see
    # test_duplicate_handoff_window_e2e.py). A legacy twin's extraction is final.
    for f in world.files.values():
        assert await world.graph.update_node(f.twin_id, CollectionNames.RECORDS.value, {"extractionStatus": COMPLETED})
    states = GraphStageStateStore(world.graph)
    clock = [0]
    import time as _t
    clock[0] = int(_t.time() * 1000)
    enrichment = FollowerEnrichment(world.graph, states, lambda _j: None, logger=logger,  # type: ignore[arg-type]
                                    clock_ms=lambda: clock[0])
    sweep = FollowerSweep(world.graph, states, enrichment, _Redriver(states), RepresentativePicker(),
                          logger=logger, clock_ms=lambda: clock[0])
    visits = []
    for _pass in range(3):
        clock[0] += DUPLICATE_RECONCILE_GRACE_MS + 1
        with for_org(world.org_id, job="dup-legacy-sweep"):
            visits.append(await sweep.run_org(world.org_id))
    stuck = []
    for name, f in world.files.items():
        if not f.copy_id:
            continue
        copy = await world.graph.get_document(f.copy_id, CollectionNames.RECORDS.value)
        if copy.get(CLASSIFY_OWED_FIELD) or copy.get("extractionStatus") not in (COMPLETED, "SKIPPED", "FAILED", "EMPTY"):
            stuck.append((name, copy.get("extractionStatus"), copy.get(CLASSIFY_OWED_FIELD),
                          copy.get(CLASSIFY_OWED_DUE_AT_FIELD), copy.get("contentRev")))
    print(f"keep_rev={keep_rev} sweep visits per pass={visits} stuck={len(stuck)} sample={stuck[:3]}")
    assert not stuck, f"{len(stuck)} copies of a legacy twin left owed/not final; visits per pass {visits}"
