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
