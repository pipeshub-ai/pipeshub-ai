"""``FollowerEnrichment.settle`` for every state in the design's table, and the snapshot formats."""

import json
from typing import Any

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.models.blocks import SemanticMetadata
from app.modules.pipeline.coordinator import FollowerRedrive
from app.modules.pipeline.followers import (
    OWED_GIVE_UP_MS,
    OWED_RETRY_CAP_MS,
    SWEEP_FAILURES_IN_A_ROW,
    RepresentativePicker,
    RevisionState,
    SettleResult,
)
from app.modules.pipeline.models import FollowerJob
from app.modules.pipeline.stages.classify import (
    RESOLUTION_SNAPSHOT_KEY,
    classification_output,
    read_resolution_snapshot,
    resolution_is_absent,
)
from app.services.graph_db.interface.graph_db_provider import OWED_SINCE_FIELD
from tests.support.followers_world import REV, VRID, World, real_coordinator

V1 = SemanticMetadata(summary="s", categories=["c"], topics=["t"]).model_dump_json()


def _row(world: World, copy_id: str = "copy-000") -> dict[str, Any]:
    return dict(world.graph.rows[copy_id])


async def _settle(world: World, stage: str = "classify", copy_id: str = "copy-000") -> SettleResult:
    state = world.states.states.get(f"vr-1:{REV}:{stage}")
    return await world.enrichment.settle(_row(world, copy_id), stage, RevisionState(state, state is not None))


@pytest.mark.asyncio
async def test_completed_output_is_written_then_marker_and_due_time_removed() -> None:
    world = World(copies=1)
    world.seed_state(ProgressStatus.COMPLETED)
    assert await _settle(world) is SettleResult.SETTLED
    row = _row(world)
    assert "classifyOwed" not in row and "classifyOwedDueAt" not in row  # absent, never false
    assert row["extractionStatus"] == "COMPLETED" and row["lastExtractionTimestamp"]
    assert ("copy-000", "classify") in world.outputs
    assert world.resolver_calls == 0 and world.model_calls == 0


@pytest.mark.asyncio
async def test_entities_completed_writes_mentions_and_leaves_the_extraction_status() -> None:
    world = World(copies=1, stage="entities")
    world.add_copy("copy-000", stages=("entities",))
    world.seed_state(ProgressStatus.COMPLETED, output='{"mentionSnapshot": {"nodes": []}}')
    assert await _settle(world, "entities") is SettleResult.SETTLED
    assert _row(world)["extractionStatus"] == "NOT_STARTED"
    assert world.outputs[("copy-000", "entities")] == "mentions"


@pytest.mark.asyncio
async def test_the_write_comes_before_the_clear() -> None:
    world = World(copies=1)
    world.seed_state(ProgressStatus.COMPLETED)
    world.fail_next_writes = 1
    with pytest.raises(RuntimeError):
        await _settle(world)
    assert _row(world)["classifyOwed"] is True and ("copy-000", "classify") not in world.outputs


@pytest.mark.asyncio
async def test_skipped_without_superseded_sets_the_outcome_and_clears() -> None:
    world = World(copies=1)
    world.seed_state(ProgressStatus.SKIPPED, output=None, reason="nothing to classify")
    assert await _settle(world) is SettleResult.SETTLED
    assert _row(world)["extractionStatus"] == "SKIPPED" and "classifyOwed" not in _row(world)


@pytest.mark.asyncio
async def test_failed_keeps_the_marker_and_removes_only_its_due_time() -> None:
    world = World(copies=1)
    world.seed_state(ProgressStatus.FAILED, output=None, reason="boom")
    assert await _settle(world) is SettleResult.KEPT
    row = _row(world)
    assert row["classifyOwed"] is True and "classifyOwedDueAt" not in row
    assert row["extractionStatus"] == "FAILED"


@pytest.mark.asyncio
async def test_a_failed_copy_shows_the_sentence_users_read_not_the_internal_reason_and_a_later_completion_clears_it() -> None:
    """The stage state keeps the internal reason (it can quote the model's output); the record's `reason` is read by users, as the twin's is."""
    from app.utils.user_errors import ENRICHMENT_FAILED
    world = World(copies=1)
    world.seed_state(ProgressStatus.FAILED, output=None, reason="validation error: input_value='the document says secret'")
    await _settle(world)
    assert _row(world)["reason"] == ENRICHMENT_FAILED and "secret" not in str(_row(world))
    world.seed_state(ProgressStatus.COMPLETED, attempt=2)
    assert await _settle(world) is SettleResult.SETTLED
    assert "reason" not in _row(world)


@pytest.mark.asyncio
async def test_a_later_completed_outcome_settles_a_failed_kept_copy() -> None:
    world = World(copies=1)
    world.seed_state(ProgressStatus.FAILED, output=None)
    await _settle(world)
    world.seed_state(ProgressStatus.COMPLETED, attempt=2)
    assert await _settle(world) is SettleResult.SETTLED
    assert "classifyOwed" not in _row(world) and _row(world)["extractionStatus"] == "COMPLETED"


@pytest.mark.asyncio
async def test_superseded_is_decided_from_the_flag_never_the_reason_text() -> None:  # M24
    world = World(copies=1)
    world.seed_state(ProgressStatus.SKIPPED, output=None, reason="superseded by a newer revision", superseded=False)
    assert await _settle(world) is SettleResult.SETTLED
    world = World(copies=1)
    world.seed_state(ProgressStatus.SKIPPED, output=None, reason="nothing to classify", superseded=True)
    assert await _settle(world) is SettleResult.REDRIVE


@pytest.mark.asyncio
async def test_a_missing_state_asks_for_a_redrive() -> None:
    world = World(copies=1)
    assert await _settle(world) is SettleResult.REDRIVE


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ProgressStatus.QUEUED, ProgressStatus.IN_PROGRESS, ProgressStatus.PAUSED])
async def test_an_in_flight_stage_leaves_the_copy_to_its_terminal_outcome(status: ProgressStatus) -> None:
    world = World(copies=1)
    world.seed_state(status, output=None)
    assert await _settle(world) is SettleResult.IN_FLIGHT
    assert _row(world)["classifyOwed"] is True


@pytest.mark.asyncio
async def test_an_unregistered_stage_removes_the_marker() -> None:
    world = World(copies=1)
    world.enrichment._stage_registered = lambda _s: False
    assert await _settle(world) is SettleResult.SETTLED
    assert "classifyOwed" not in _row(world)


@pytest.mark.asyncio
async def test_a_copy_that_moved_revision_is_orphaned_and_its_markers_removed() -> None:
    world = World(copies=1)
    world.seed_state(ProgressStatus.COMPLETED)
    world.graph.rows["copy-000"]["indexingStatus"] = "IN_PROGRESS"
    assert await _settle(world) is SettleResult.ORPHAN
    assert "classifyOwed" not in _row(world)
    assert world.enrichment.counters["marker_orphaned"] == 1


@pytest.mark.asyncio
async def test_a_cleared_marker_is_a_no_op() -> None:
    world = World(copies=1)
    world.seed_state(ProgressStatus.COMPLETED)
    stale_row = _row(world)
    world.graph.rows["copy-000"].pop("classifyOwed")
    state = world.states.states[f"vr-1:{REV}:classify"]
    assert await world.enrichment.settle(stale_row, "classify", RevisionState(state, True)) is SettleResult.SKIPPED_NOOP
    assert ("copy-000", "classify") in world.outputs  # idempotent write
    assert world.graph.rows["copy-000"]["extractionStatus"] == "NOT_STARTED"  # the CAS did not land


@pytest.mark.asyncio
async def test_v1_output_with_a_live_twin_copies_the_twins_edges_with_no_resolver() -> None:
    world = World(copies=1)
    world.graph.rows["owner"] = {"id": "owner", "orgId": "org-1", "contentRev": REV, "indexingStatus": "COMPLETED"}
    world.seed_state(ProgressStatus.COMPLETED, output=V1)
    assert await _settle(world) is SettleResult.SETTLED
    assert world.outputs[("copy-000", "classify")] == "twin:owner" and world.resolver_calls == 0


@pytest.mark.asyncio
async def test_v1_output_without_a_twin_resolves_once_for_the_revision() -> None:
    world = World(copies=3)
    world.seed_state(ProgressStatus.COMPLETED, output=V1)
    for copy_id in ("copy-000", "copy-001", "copy-002"):
        assert await _settle(world, copy_id=copy_id) is SettleResult.SETTLED
    assert world.resolver_calls == 1
    assert read_resolution_snapshot(world.states.states[f"vr-1:{REV}:classify"].output) is not None


def test_a_v2_output_parses_as_v1_with_the_current_semantic_metadata() -> None:  # rollback
    metadata = SemanticMetadata(summary="s", categories=["c"], topics=["t"], languages=["English"])
    v2 = classification_output(metadata, {"mode": "apply", "entries": [{"key": "k"}]})
    assert json.loads(v2)[RESOLUTION_SNAPSHOT_KEY]
    assert SemanticMetadata.model_validate_json(v2) == SemanticMetadata.model_validate_json(metadata.model_dump_json())
    assert read_resolution_snapshot(v2) == {"mode": "apply", "entries": [{"key": "k"}]}
    assert read_resolution_snapshot(metadata.model_dump_json()) is None


def test_a_nested_envelope_would_have_parsed_empty_which_is_why_the_shape_is_additive() -> None:  # M27
    nested = json.dumps({"v": 2, "metadata": json.loads(V1), "resolution": {}})
    parsed = SemanticMetadata.model_validate_json(nested)
    assert parsed != SemanticMetadata.model_validate_json(V1)


def test_a_v2_entities_output_reads_back_as_v1_through_read_stored_extraction() -> None:
    from app.modules.named_entities.domain.models import (
        NamedEntityExtraction,
        read_stored_extraction,
    )
    from app.modules.pipeline.stages.entities import entities_output

    extraction = NamedEntityExtraction(status="COMPLETED", termination_reason="deterministic", entities=[])
    v2 = entities_output(extraction, {"nodes": [{"key": "k"}], "values": []})
    assert read_stored_extraction(json.loads(v2)) == read_stored_extraction(json.loads(extraction.model_dump_json()))


def test_the_entity_resolution_snapshot_round_trips_to_the_same_keys() -> None:
    from app.modules.entity_resolution.models import (
        CATEGORY,
        TOPIC,
        EntityResolution,
        ResolutionMode,
        ResolvedEntity,
    )

    resolution = EntityResolution(org_id="org-1", mode=ResolutionMode.APPLY)
    finance = ResolvedEntity(CATEGORY, "cat-key", "Finance", "finance", False, "tier0", extracted_names=["finance dept"])
    resolution.add(finance)
    resolution.by_extracted[(CATEGORY.collection, "finance dept")] = finance
    resolution.add(ResolvedEntity(TOPIC, "top-key", "Budgets", "budgets", True, "new"))
    rebuilt = EntityResolution.from_snapshot("org-1", json.loads(json.dumps(resolution.snapshot())))
    for collection, name in ((CATEGORY.collection, "Finance"), (CATEGORY.collection, "finance dept"), (TOPIC.collection, "Budgets")):
        a, b = resolution.get(collection, name), rebuilt.get(collection, name)
        assert (a.key, a.name, a.normalized) == (b.key, b.name, b.normalized)
        assert b.is_new is False and b.new_aliases == []


@pytest.mark.asyncio
async def test_an_output_that_resolved_nothing_settles_a_copy_with_no_twin_without_a_resolver() -> None:
    """Resolution off or shadow: the save has no snapshot to keep, and says so. A copy with no live twin is written from that output, where an
    output of an earlier release (no key) is resolved for once per revision."""
    world = World(copies=1)
    output = classification_output(SemanticMetadata(summary="s", categories=["c"], topics=["t"]), None)
    assert resolution_is_absent(output) and not resolution_is_absent(V1)
    assert read_resolution_snapshot(output) is None
    world.seed_state(ProgressStatus.COMPLETED, output=output)
    assert await _settle(world) is SettleResult.SETTLED
    assert world.resolver_calls == 0
    assert ("copy-000", "classify") in world.outputs
    assert "classifyOwed" not in _row(world)


@pytest.mark.asyncio
async def test_a_revision_whose_visit_fails_keeps_no_other_from_its_turn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World(copies=0)
    world.add_copy("copy-a", rev="rev-bad", stages=("classify", "entities"))
    world.add_copy("copy-b", rev="rev-good", stages=("classify", "entities"))
    world.clock.now_ms = max(int(r["classifyOwedDueAt"]) for r in world.graph.rows.values())
    asked: list[tuple[str, str]] = []

    async def redrive(vrid: str, rev: str, stage: str, representative: object, *, org_id: str) -> FollowerRedrive:
        asked.append((rev, stage))
        if rev == "rev-bad":
            raise RuntimeError(stage)
        return FollowerRedrive.CLAIMED

    world.redriver.redrive_for_followers = redrive  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="classify"):
        await world.sweep.run_org("org-1")
    assert asked == [("rev-bad", "classify"), ("rev-good", "classify"), ("rev-bad", "entities"), ("rev-good", "entities")]
    # Each has its own line, the raised one too.
    lines = [r for r in caplog.records if r.getMessage().startswith("followers.visit_failed")]
    assert [(getattr(r, "virtual_record_id", None), getattr(r, "stage", None)) for r in lines] == [("vr-1", "classify"), ("vr-1", "entities")]


def _failing_world(revs: list[str], *, bad: str) -> tuple[World, list[str]]:
    """One due copy per revision, in this order; a redrive of a revision that starts with ``bad`` raises."""
    world = World(copies=0)
    for index, rev in enumerate(revs):
        world.add_copy(f"copy-{index}", rev=rev)
    world.clock.now_ms = max(int(r["classifyOwedDueAt"]) for r in world.graph.rows.values())
    asked: list[str] = []

    async def redrive(vrid: str, rev: str, stage: str, representative: object, *, org_id: str) -> FollowerRedrive:
        asked.append(rev)
        if rev.startswith(bad):
            raise RuntimeError(rev)
        return FollowerRedrive.CLAIMED

    world.redriver.redrive_for_followers = redrive  # type: ignore[method-assign]
    return world, asked


@pytest.mark.asyncio
async def test_a_copy_behind_a_page_of_failing_ones_is_visited_by_the_next_pass() -> None:
    world, asked = _failing_world(["bad-1", "bad-2", "good"], bad="bad")
    world.sweep._page = 2
    now = world.clock.now_ms
    with pytest.raises(RuntimeError, match="bad-1"):
        await world.sweep.run_org("org-1")
    assert asked == ["bad-1", "bad-2"]
    assert all(_row(world, copy)["classifyOwedDueAt"] > now for copy in ("copy-0", "copy-1"))

    assert await world.sweep.run_org("org-1") == 1
    assert asked == ["bad-1", "bad-2", "good"]
    # The failed ones still owe, and have their turn again at their new time.
    assert world.owed() == ["copy-0", "copy-1", "copy-2"]


@pytest.mark.asyncio
async def test_a_failed_visit_whose_copies_cannot_be_deferred_ends_nothing(caplog: pytest.LogCaptureFixture) -> None:
    world, asked = _failing_world(["bad", "good"], bad="bad")
    due_time = world.graph.set_owed_due_time

    async def refuse(record_id: str, *args: object, **kwargs: object) -> bool:
        if record_id == "copy-0":
            raise ConnectionError("store down")
        return await due_time(record_id, *args, **kwargs)

    world.graph.set_owed_due_time = refuse  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="bad"):
        await world.sweep.run_org("org-1")
    assert asked == ["bad", "good"]
    assert [r.getMessage().split()[0] for r in caplog.records if "_failed" in r.getMessage()] == ["followers.visit_failed", "followers.defer_failed"]


@pytest.mark.asyncio
async def test_a_store_outage_gives_no_copy_up_however_long_it_has_owed() -> None:
    world, _ = _failing_world(["old"], bad="none")
    now = world.clock.now_ms
    world.graph.rows["copy-0"][OWED_SINCE_FIELD] = now - 2 * OWED_GIVE_UP_MS

    async def down(_key: str) -> None:
        raise ConnectionError("store down")

    world.states.get = down  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await world.sweep.run_org("org-1")
    row = _row(world, "copy-0")
    assert (row["classifyOwed"], row["classifyOwedDueAt"], row["extractionStatus"]) == (True, now + OWED_RETRY_CAP_MS, "NOT_STARTED")


@pytest.mark.asyncio
async def test_failures_in_a_row_end_the_pass_and_a_visit_between_them_does_not_count() -> None:
    world, asked = _failing_world([f"bad-{n}" for n in range(SWEEP_FAILURES_IN_A_ROW + 3)], bad="bad")
    with pytest.raises(RuntimeError, match="bad-0"):
        await world.sweep.run_org("org-1")
    assert len(asked) == SWEEP_FAILURES_IN_A_ROW

    half = [f"bad-{n}" for n in range(SWEEP_FAILURES_IN_A_ROW - 1)]
    world, asked = _failing_world([*half, "good", *(f"{rev}-again" for rev in half)], bad="bad")
    with pytest.raises(RuntimeError, match="bad-0"):
        await world.sweep.run_org("org-1")
    assert len(asked) == 2 * len(half) + 1


@pytest.mark.asyncio
async def test_a_copy_no_stage_could_take_is_not_given_up_however_long_it_has_owed() -> None:
    world = World(copies=1)
    world.seed_state(ProgressStatus.SKIPPED, output=None, superseded=True)

    async def busy(_copy_id: str) -> bool:
        return False

    world.sweep._picker = RepresentativePicker(None, busy)
    now = world.clock.now_ms = int(_row(world)["classifyOwedDueAt"])
    world.graph.rows["copy-000"][OWED_SINCE_FIELD] = now - 2 * OWED_GIVE_UP_MS
    assert await world.sweep.run_org("org-1") == 1
    assert not world.redriver.picks
    row = _row(world)
    assert (row["classifyOwed"], row["classifyOwedDueAt"], row["extractionStatus"]) == (True, now + OWED_RETRY_CAP_MS, "NOT_STARTED")


@pytest.mark.asyncio
@pytest.mark.parametrize("state_org", ["org-2", None])
@pytest.mark.parametrize("path", ["follower", "sweep", "inline"])
async def test_a_stage_state_counts_only_for_its_own_organization(path: str, state_org: str | None) -> None:
    """The copy ends as one whose revision has no state here: from no output and with no redrive."""
    world = World(copies=1)
    seeded = world.seed_state(ProgressStatus.COMPLETED, org_id=state_org)
    asked: list[str | None] = []

    async def seen(vrid: str, rev: str, *, org_id: str | None = None) -> bool:
        asked.append(org_id)
        return False

    world.redriver.has_seen_revision = seen  # type: ignore[method-assign]
    if path == "follower":
        await world.handler.handle(FollowerJob(org_id="org-1", virtual_record_id="vr-1", rev=REV, stage="classify"))
    elif path == "sweep":
        world.clock.now_ms = int(_row(world)["classifyOwedDueAt"])
        await world.sweep.run_org("org-1")
    else:
        await world.sweep.settle_copy("copy-000", "classify")
    assert asked == ["org-1"]
    assert not world.outputs and not world.redriver.picks
    assert _row(world)["extractionStatus"] == "SKIPPED"
    assert world.states.states[seeded.key] == seeded


@pytest.mark.asyncio
async def test_a_follower_job_of_a_state_leaves_a_state_of_another_organization_as_it_is() -> None:
    world = World(copies=1)
    seeded = world.seed_state(ProgressStatus.COMPLETED, org_id="org-2")
    await world.handler.handle(FollowerJob(org_id="org-1", virtual_record_id="vr-1", rev=REV, stage="classify", row=True, attempt=1))
    assert not world.outputs and world.owed() == ["copy-000"]
    assert world.states.states[seeded.key] == seeded


async def _visit(world: World, path: str) -> None:
    """The copies of org-1 reach their state by one of the ways a copy is settled."""
    if path == "follower":
        await world.handler.handle(FollowerJob(org_id="org-1", virtual_record_id=VRID, rev=REV, stage=world.stage))
    elif path == "terminal":
        await world.handler.handle(FollowerJob(org_id="org-1", virtual_record_id=VRID, rev=REV, stage=world.stage, row=True, attempt=1))
    elif path == "sweep":
        world.clock.now_ms = int(_row(world)["classifyOwedDueAt" if world.stage == "classify" else "entitiesOwedDueAt"])
        await world.sweep.run_org("org-1")
    else:
        await world.sweep.settle_copy("copy-000", world.stage)


def _record_of_another_organization(world: World, key: str = "theirs") -> None:
    world.graph.rows[key] = {
        "id": key, "orgId": "org-2", "virtualRecordId": VRID, "contentRev": REV, "indexingStatus": "COMPLETED",
        "extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5,
    }


def _world_of(stage: str) -> World:
    world = World(copies=0, stage=stage)
    world.add_copy("copy-000", stages=(stage,))
    return world


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["classify", "entities"])
@pytest.mark.parametrize("path", ["follower", "terminal", "sweep", "inline"])
@pytest.mark.parametrize("holder", ["theirs", "another-of-theirs"], ids=["record there", "record gone"])
async def test_a_state_whose_records_are_of_another_organization_gives_its_copies_nothing(stage: str, path: str, holder: str) -> None:
    """Its last run was for ``theirs``: the copy ends as one whose revision has no state here, and is not visited again."""
    world = _world_of(stage)
    _record_of_another_organization(world, holder)
    seeded = world.seed_state(
        ProgressStatus.COMPLETED, output='{"resolutionSnapshot": {}, "mentionSnapshot": {}}', record_ids=("theirs",)
    )
    await _visit(world, path)
    assert not world.outputs and not world.redriver.picks and not world.owed()
    if stage == "classify":
        assert _row(world)["extractionStatus"] == "SKIPPED"
    state = world.states.states[seeded.key]
    assert (state.output, state.followers_due) == (seeded.output, path != "terminal")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["follower", "terminal", "sweep", "inline"])
async def test_a_copy_of_such_a_state_takes_the_outcome_of_a_twin_of_its_own(path: str) -> None:
    world = _world_of("classify")
    _record_of_another_organization(world)
    world.graph.rows["twin"] = {**world.graph.rows["theirs"], "id": "twin", "orgId": "org-1"}
    world.seed_state(ProgressStatus.COMPLETED, record_ids=("theirs",))
    await _visit(world, path)
    assert world.twin_copies == [("twin", "copy-000")] and not world.outputs
    assert _row(world)["extractionStatus"] == "COMPLETED" and not world.owed()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["classify", "entities"])
async def test_edges_are_copied_only_from_a_twin_of_the_states_organization(stage: str) -> None:
    world = _world_of(stage)
    _record_of_another_organization(world)
    world.seed_state(ProgressStatus.COMPLETED, output=V1, record_ids=("theirs",))
    assert await _settle(world, stage) is SettleResult.SETTLED
    assert world.outputs[("copy-000", stage)] != "twin:theirs"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["follower", "sweep", "inline"])
@pytest.mark.parametrize(
    "states", [{"embed": "org-2"}, {"embed": "org-1", "classify": "org-2"}, {"embed": "org-2", "classify": "org-2"}],
    ids=["embed theirs", "classify theirs", "both theirs"],
)
async def test_copies_whose_revision_another_organization_holds_run_nothing_and_end(states: dict[str, str], path: str) -> None:
    world = _world_of("classify")
    coordinator, producer = real_coordinator(world)
    world.handler._redriver = world.sweep._redriver = coordinator
    for stage, org_id in states.items():
        superseded = stage == "classify"
        status = ProgressStatus.SKIPPED if superseded else ProgressStatus.COMPLETED
        world.seed_state(status, stage=stage, org_id=org_id, output=None, superseded=superseded)
    before = dict(world.states.states)
    await _visit(world, path)
    assert producer.sent == [] and world.states.states == before
    assert _row(world)["extractionStatus"] == "SKIPPED" and not world.owed()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["follower", "sweep"])
async def test_copies_of_a_superseded_state_of_their_organization_still_get_their_run(path: str) -> None:
    world = _world_of("classify")
    coordinator, producer = real_coordinator(world)
    world.handler._redriver = world.sweep._redriver = coordinator
    world.seed_state(ProgressStatus.COMPLETED, stage="embed", output=None)
    world.seed_state(ProgressStatus.SKIPPED, output=None, superseded=True)
    await _visit(world, path)
    [job] = producer.jobs()
    assert (job["orgId"], job["recordIds"]) == ("org-1", ["copy-000"])
