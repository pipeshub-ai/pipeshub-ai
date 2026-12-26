"""A COMPLETED classification of a revision gives its enrichment to the copies a legacy settle finalised without one."""

import pytest

from app.modules.pipeline.models import ProgressStatus
from tests.support.followers_world import REV, VRID, World


def _finalised(world: World, key: str, status: str, **fields: object) -> None:
    world.graph.rows[key] = {
        "id": key, "orgId": "org-1", "virtualRecordId": VRID, "contentRev": REV, "indexingStatus": "COMPLETED",
        "extractionStatus": status, "reason": "no_enrichment_source", **fields,
    }


def _twin(world: World) -> None:
    world.graph.rows["twin"] = {
        "id": "twin", "orgId": "org-1", "virtualRecordId": VRID, "contentRev": REV, "indexingStatus": "COMPLETED",
        "extractionStatus": "COMPLETED", "lastExtractionTimestamp": 5,
    }


@pytest.mark.asyncio
async def test_the_twins_completed_classification_marks_the_copies_a_legacy_settle_finalised_as_owing_again() -> None:
    world = World(copies=0)
    _twin(world)
    _finalised(world, "skipped", "SKIPPED")
    _finalised(world, "failed", "FAILED", reason=None)
    world.graph.rows["other-content"] = {**world.graph.rows["skipped"], "id": "other-content", "contentRev": "rev-z"}
    world.seed_state(ProgressStatus.COMPLETED, followers_due=True)
    await world.publisher.publish_terminal("org-1", VRID, REV, "classify", 1)
    await world.drain()
    assert world.enrichment.counters["finalised_reowed"] == 2
    for key in ("skipped", "failed"):
        row = world.graph.rows[key]
        assert row["extractionStatus"] == "COMPLETED" and not row.get("classifyOwed"), f"{key} was not given the revision's classification: {row}"
    assert world.graph.rows["other-content"]["extractionStatus"] == "SKIPPED", "a copy of other content is not given this revision's outcome"
    assert world.graph.rows["twin"]["extractionStatus"] == "COMPLETED"


@pytest.mark.asyncio
async def test_a_classification_that_did_not_complete_re_owes_nothing() -> None:
    world = World(copies=0)
    _twin(world)
    _finalised(world, "skipped", "SKIPPED")
    world.seed_state(ProgressStatus.SKIPPED, followers_due=True)
    await world.publisher.publish_terminal("org-1", VRID, REV, "classify", 1)
    await world.drain()
    assert world.enrichment.counters["finalised_reowed"] == 0
    assert world.graph.rows["skipped"]["extractionStatus"] == "SKIPPED"


@pytest.mark.asyncio
async def test_only_a_classification_heals_not_the_entities_stage() -> None:
    world = World(copies=0, stage="entities")
    _twin(world)
    _finalised(world, "skipped", "SKIPPED")
    world.seed_state(ProgressStatus.COMPLETED, stage="entities", followers_due=True)
    await world.publisher.publish_terminal("org-1", VRID, REV, "entities", 1)
    await world.drain()
    assert world.enrichment.counters["finalised_reowed"] == 0
    assert world.graph.rows["skipped"]["extractionStatus"] == "SKIPPED"


@pytest.mark.asyncio
async def test_a_deleted_record_is_never_re_owed() -> None:
    world = World(copies=0)
    _twin(world)
    _finalised(world, "deleted", "SKIPPED", isDeleted=True)
    _finalised(world, "live", "SKIPPED")
    world.seed_state(ProgressStatus.COMPLETED, followers_due=True)
    await world.publisher.publish_terminal("org-1", VRID, REV, "classify", 1)
    await world.drain()
    assert world.enrichment.counters["finalised_reowed"] == 1
    assert world.graph.rows["deleted"]["extractionStatus"] == "SKIPPED" and not world.graph.rows["deleted"].get("classifyOwed")


@pytest.mark.asyncio
@pytest.mark.parametrize("headline_first", [True, False])
async def test_the_heal_does_not_depend_on_the_twins_headline_being_written_before_the_follower_runs(headline_first: bool) -> None:
    """The worker publishes the terminal follower before it writes the twin's extractionStatus: whichever the follower reads, the copy is given
    the classification the stage state holds."""
    world = World(copies=0)
    _twin(world)
    if not headline_first:
        world.graph.rows["twin"].update(extractionStatus="IN_PROGRESS", lastExtractionTimestamp=None)
    _finalised(world, "copy", "SKIPPED")
    world.seed_state(ProgressStatus.COMPLETED, followers_due=True)
    await world.publisher.publish_terminal("org-1", VRID, REV, "classify", 1)
    await world.drain()
    assert world.enrichment.counters["finalised_reowed"] == 1
    row = world.graph.rows["copy"]
    assert row["extractionStatus"] == "COMPLETED" and not row.get("classifyOwed"), row


@pytest.mark.asyncio
async def test_a_copy_a_legacy_pass_finalises_after_the_twins_follower_looked_is_given_the_classification() -> None:
    """The legacy settle has checked its snapshot and is about to write; the twin is classified, and its follower reads the group and then the owing
    copies before that write lands. The copy is finalised SKIPPED on the old snapshot, and nothing looks at it again unless the pass heals it."""
    import asyncio

    world = World(copies=0)
    world.graph.rows["twin"] = {
        "id": "twin", "orgId": "org-1", "virtualRecordId": VRID, "contentRev": REV, "indexingStatus": "COMPLETED",
        "extractionStatus": "SKIPPED", "reason": "nothing_to_classify",
    }
    world.add_copy("copy")
    world.graph.rows["copy"]["classifyOwed"] = True
    world.graph.rows["copy"]["classifyOwedDueAt"] = 0

    async def never_seen(vrid: str, rev: str, *, org_id: str | None = None) -> bool:
        return False

    world.redriver.has_seen_revision = never_seen  # type: ignore[method-assign]
    checked, release = asyncio.Event(), asyncio.Event()
    real_snapshot = world.enrichment._snapshot_current

    async def snapshot_then_wait(group, final):  # noqa: ANN202
        current = await real_snapshot(group, final)
        checked.set()
        await release.wait()
        return current

    world.enrichment._snapshot_current = snapshot_then_wait  # type: ignore[method-assign]
    sweep = asyncio.create_task(world.sweep.run_org("org-1"))
    await checked.wait()
    world.graph.rows["twin"].update(extractionStatus="COMPLETED", lastExtractionTimestamp=5, reason=None)
    world.seed_state(ProgressStatus.COMPLETED, followers_due=True)
    real_owed = world.graph.owed_copies_for_revision
    first = True

    async def owed_after_the_legacy_write(*args, **kwargs):  # noqa: ANN202
        nonlocal first
        if first:
            first = False
            release.set()
            await sweep      # the legacy settle writes its outcome after the follower read the group and before it reads the owing copies
        return await real_owed(*args, **kwargs)

    world.graph.owed_copies_for_revision = owed_after_the_legacy_write  # type: ignore[method-assign]
    await world.publisher.publish_terminal("org-1", VRID, REV, "classify", 1)
    await world.drain()
    row = world.graph.rows["copy"]
    assert row["extractionStatus"] != "SKIPPED" or row.get("classifyOwed"), f"the copy stayed finalised on the old snapshot: {row}"


@pytest.mark.asyncio
async def test_a_heal_whose_state_read_fails_still_gives_the_copy_the_classification_the_group_holds() -> None:
    world = World(copies=0)
    _twin(world)
    _finalised(world, "copy", "SKIPPED")

    async def broken(key: str) -> None:
        raise RuntimeError("state store down")

    world.enrichment._states.get = broken  # type: ignore[method-assign]
    await world.enrichment.heal_after_legacy("org-1", VRID, REV)
    row = world.graph.rows["copy"]
    assert row["extractionStatus"] != "SKIPPED" or row.get("classifyOwed"), row


@pytest.mark.asyncio
async def test_a_copy_given_up_unsettled_is_re_owed_by_the_revisions_completed_classification() -> None:
    from app.modules.pipeline.followers import OWED_UNSETTLED

    world = World(copies=0)
    _twin(world)
    _finalised(world, "given-up", "SKIPPED", reason=OWED_UNSETTLED, lastExtractionTimestamp=9)
    world.seed_state(ProgressStatus.COMPLETED, followers_due=True)
    await world.publisher.publish_terminal("org-1", VRID, REV, "classify", 1)
    await world.drain()
    row = world.graph.rows["given-up"]
    assert world.enrichment.counters["finalised_reowed"] == 1
    assert row["extractionStatus"] == "COMPLETED" and not row.get("classifyOwed") and not row.get("reason"), row


@pytest.mark.asyncio
async def test_a_copy_given_up_at_the_cap_while_its_twin_ends_is_given_the_classification() -> None:
    """The pass reads the twin still IN_PROGRESS and gives the copy up (the retry cap is over); the twin ends before that write lands. The give-up
    ends the copy SKIPPED, so the pass heals it like any copy a legacy settle finalised, instead of leaving it for a stage follower that may not come."""
    from app.modules.pipeline.followers import OWED_GIVE_UP_MS, OWED_UNSETTLED
    from app.services.graph_db.interface.graph_db_provider import OWED_SINCE_FIELD

    world = World(copies=0)
    world.graph.rows["twin"] = {
        "id": "twin", "orgId": "org-1", "virtualRecordId": VRID, "contentRev": REV, "indexingStatus": "COMPLETED",
        "extractionStatus": "IN_PROGRESS", "lastExtractionTimestamp": 1,
    }
    world.add_copy("copy")
    world.graph.rows["copy"].update(classifyOwed=True, classifyOwedDueAt=0, **{OWED_SINCE_FIELD: world.clock() - OWED_GIVE_UP_MS - 1})

    async def never_seen(vrid: str, rev: str, *, org_id: str | None = None) -> bool:
        return False

    world.redriver.has_seen_revision = never_seen  # type: ignore[method-assign]
    real_finish = world.enrichment._finish

    async def twin_ends_then_finish(*args, **kwargs):  # noqa: ANN202
        world.graph.rows["twin"].update(extractionStatus="COMPLETED", lastExtractionTimestamp=5)
        return await real_finish(*args, **kwargs)

    world.enrichment._finish = twin_ends_then_finish  # type: ignore[method-assign]
    await world.sweep.run_org("org-1")
    row = world.graph.rows["copy"]
    assert world.enrichment.counters["owed_given_up"] == 1
    assert not (row["extractionStatus"] == "SKIPPED" and row.get("reason") == OWED_UNSETTLED and not row.get("classifyOwed")), row


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [{"org_id": "org-2"}, {"record_ids": ("theirs",)}], ids=["their state", "their records"])
async def test_a_classification_of_another_organization_heals_no_copy(state: dict[str, object]) -> None:
    world = World(copies=0)
    _finalised(world, "skipped", "SKIPPED")
    world.graph.rows["theirs"] = {**world.graph.rows["skipped"], "id": "theirs", "orgId": "org-2", "extractionStatus": "COMPLETED", "reason": None}
    world.seed_state(ProgressStatus.COMPLETED, **state)
    before = dict(world.graph.rows["skipped"])
    await world.enrichment.heal_after_legacy("org-1", VRID, REV)
    assert world.graph.rows["skipped"] == before
