"""When a stage may be run again for copies: on a store that keeps stage states by organization always, elsewhere only with exactly one
organization. The real ``Coordinator`` behind both callers, the copy sweep and the follower job."""

import copy
import logging
from typing import Any

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.followers import (
    OWED_GIVE_UP_MS,
    OWED_RETRY_CAP_MS,
    may_run_for_followers,
)
from app.modules.pipeline.models import FollowerJob, stage_state_key
from app.modules.pipeline.policy import DEFAULT_POLICY, PipelinePolicy
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.stages.classify import ClassifyStage
from app.modules.pipeline.stages.entities import EntitiesStage
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.support.followers_world import ORG, VRID, World
from tests.unit.modules.pipeline.fakes import RecordingHeadlines, RecordingProducer

ONE = [{"_key": ORG, "isActive": True}]
TWO = [*ONE, {"_key": "org-2", "isActive": False}]
NEW_REV = "rev-needs-a-run"


class _Held:
    """``copy-000`` only needs settling and is due first; ``copy-run``, on another revision, needs the stage to run again."""

    def __init__(self, *, by_org: bool, orgs: list[dict[str, Any]] | None, stage: str = "classify", state_org: str = ORG) -> None:
        self.world = world = World(copies=0, stage=stage)
        self.stage, self.orgs = stage, orgs
        self.unmarked: list[dict[str, Any]] = []
        world.graph.stage_states_by_org = by_org  # type: ignore[attr-defined]
        world.graph.get_all_orgs = self._get_all_orgs  # type: ignore[attr-defined]
        world.graph.get_nodes_by_filters = self._get_nodes_by_filters  # type: ignore[attr-defined]
        world.add_copy("copy-run", rev=NEW_REV, stages=(stage,))
        world.add_copy("copy-000", stages=(stage,))
        settled = world.seed_state(ProgressStatus.COMPLETED, stage=stage, output=None)
        embed = settled.model_copy(update={
            "key": stage_state_key(VRID, NEW_REV, "embed"), "rev": NEW_REV, "stage": "embed", "org_id": state_org, "followers_due": False,
        })
        world.states.put(embed)
        world.clock.now_ms = max(int(r[f"{stage}OwedDueAt"]) for r in world.graph.rows.values())
        registry = StageRegistry()
        registry.register_external("embed")
        registry.register(ClassifyStage())
        registry.register(EntitiesStage())
        self.producer = RecordingProducer()

        async def policy(_org_id: str) -> PipelinePolicy:
            return DEFAULT_POLICY

        logger = logging.getLogger("held-runs")
        coordinator = Coordinator(
            registry, world.states, RecordingHeadlines(), self.producer,  # type: ignore[arg-type]
            policy_for=policy, logger=logger, clock_ms=world.clock,
            may_run_for_followers=lambda: may_run_for_followers(world.graph, logger),  # type: ignore[arg-type]
        )
        world.handler._redriver = world.sweep._redriver = coordinator

    async def _get_all_orgs(self, *, active: bool, raise_on_error: bool) -> list[dict[str, Any]]:
        assert not active and raise_on_error, "inactive organizations count, and a failed read is not an empty install"
        if self.orgs is None:
            raise ConnectionError("store down")
        return self.orgs

    async def _get_nodes_by_filters(self, collection: str, filters: dict[str, Any], *, raise_on_error: bool) -> list[dict[str, Any]]:
        assert (collection, filters, raise_on_error) == ("organizations", {"isExternal": None}, True)
        return self.unmarked

    def row(self, copy_id: str) -> dict[str, Any]:
        return self.world.graph.rows[copy_id]

    async def by_sweep(self) -> None:
        await self.world.sweep.run_org(ORG)

    async def by_job(self) -> None:
        job = FollowerJob(org_id=ORG, virtual_record_id=VRID, rev=NEW_REV, stage=self.stage)
        self.world.queue.append(job.model_dump(mode="json", by_alias=True))
        assert await self.world.drain() == 1, "acknowledged, not delivered again"


def test_only_postgres_keeps_stage_states_by_organization() -> None:
    assert PostgresGraphProvider.stage_states_by_org
    assert not Neo4jProvider.stage_states_by_org
    assert not ArangoHTTPProvider.stage_states_by_org


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["by_sweep", "by_job"])
@pytest.mark.parametrize(("by_org", "orgs"), [(True, TWO), (True, None), (False, ONE)])
async def test_the_run_is_started(caller: str, by_org: bool, orgs: list[dict[str, Any]] | None) -> None:
    held = _Held(by_org=by_org, orgs=orgs)
    await getattr(held, caller)()
    assert [(job["stage"], job["recordIds"]) for job in held.producer.jobs()] == [("classify", ["copy-run"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["by_sweep", "by_job"])
@pytest.mark.parametrize("orgs", [TWO, None, []])
async def test_nothing_is_started_written_or_given_up(
    caller: str, orgs: list[dict[str, Any]] | None, caplog: pytest.LogCaptureFixture
) -> None:
    held = _Held(by_org=False, orgs=orgs)
    held.row("copy-run")["owedSince"] = held.world.clock.now_ms - 2 * OWED_GIVE_UP_MS
    row, states = copy.deepcopy(held.row("copy-run")), dict(held.world.states.states)
    with caplog.at_level(logging.WARNING):
        await getattr(held, caller)()
        await getattr(held, caller)()
    assert held.producer.sent == []
    assert held.row("copy-run") == row
    assert held.world.states.states == states
    said = [r.getMessage() for r in caplog.records if "need a new classification" in r.getMessage()]
    assert len(said) == 1
    assert not any(name in said[0] for name in (ORG, VRID, "copy-run"))


@pytest.mark.asyncio
async def test_a_copy_that_only_needs_settling_settles_with_two_organizations() -> None:
    held = _Held(by_org=False, orgs=TWO)
    await held.by_sweep()
    assert "classifyOwed" not in held.row("copy-000")
    assert held.row("copy-000")["extractionStatus"] == "COMPLETED"
    assert held.row("copy-run")["classifyOwed"]


@pytest.mark.asyncio
async def test_an_organization_added_while_the_process_runs_is_counted() -> None:
    held = _Held(by_org=False, orgs=ONE)
    assert await may_run_for_followers(held.world.graph, logging.getLogger("held-runs"))  # type: ignore[arg-type]
    held.orgs = TWO
    await held.by_sweep()
    assert held.producer.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["classify", "entities"])
async def test_a_state_that_names_another_organization_is_not_used(stage: str) -> None:
    """Its copy is read again later, however long it has waited, and the ones after it have their turn."""
    held = _Held(by_org=False, orgs=ONE, stage=stage, state_org="org-gone")
    due = f"{stage}OwedDueAt"
    now = held.world.clock.now_ms
    held.row("copy-run").update({"owedSince": now - 2 * OWED_GIVE_UP_MS, due: now - 1})
    states = dict(held.world.states.states)
    await held.by_sweep()
    await held.by_job()
    assert held.producer.sent == []
    assert held.world.states.states == states
    assert held.row("copy-run")[f"{stage}Owed"] and held.row("copy-run")[due] == now + OWED_RETRY_CAP_MS
    assert f"{stage}Owed" not in held.row("copy-000")


@pytest.mark.asyncio
async def test_an_organization_the_listing_leaves_out_is_counted() -> None:
    """ArangoDB's listing leaves out one whose ``isExternal`` is stored as null; one both reads name counts once."""
    held = _Held(by_org=False, orgs=ONE)
    logger = logging.getLogger("held-runs")
    held.unmarked = [*ONE]
    assert await may_run_for_followers(held.world.graph, logger)  # type: ignore[arg-type]
    held.unmarked = [{"_key": "org-null", "isExternal": None}]
    assert not await may_run_for_followers(held.world.graph, logger)  # type: ignore[arg-type]


def _with_a_copy_whose_visit_fails(held: _Held) -> None:
    """``copy-bad`` is due first; the only state of its revision names no organization, so no job can be made from it."""
    world = held.world
    world.add_copy("copy-bad", rev="rev-bad", stages=(held.stage,))
    held.row("copy-bad")["classifyOwedDueAt"] = world.clock.now_ms - 1
    embed = world.states.states[stage_state_key(VRID, NEW_REV, "embed")]
    world.states.put(embed.model_copy(update={"key": stage_state_key(VRID, "rev-bad", "embed"), "rev": "rev-bad", "org_id": ""}))


@pytest.mark.asyncio
@pytest.mark.parametrize("orgs", [TWO, None])
async def test_a_failed_visit_ends_the_pass_and_puts_nothing_off_where_no_run_may_start(orgs: list[dict[str, Any]] | None) -> None:
    held = _Held(by_org=False, orgs=orgs)
    _with_a_copy_whose_visit_fails(held)
    rows = copy.deepcopy(held.world.graph.rows)
    for _ in range(2):
        with pytest.raises(ValueError, match="no organisation"):
            await held.by_sweep()
    assert held.world.graph.rows == rows and held.producer.sent == []


@pytest.mark.asyncio
async def test_a_copy_whose_visit_failed_once_is_visited_by_the_next_pass_where_no_run_may_start() -> None:
    """A later due time would put it behind the copy whose run is held, where no pass comes."""
    held = _Held(by_org=False, orgs=TWO)
    read = held.world.states.get

    async def time_out_once(key: str) -> object:
        held.world.states.get = read  # type: ignore[method-assign]
        raise TimeoutError(key)

    held.world.states.get = time_out_once  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        await held.by_sweep()
    await held.by_sweep()
    assert held.row("copy-000")["extractionStatus"] == "COMPLETED"


@pytest.mark.asyncio
@pytest.mark.parametrize(("by_org", "orgs"), [(True, TWO), (False, ONE)])
async def test_the_pass_goes_on_after_a_failed_visit_where_runs_may_start(by_org: bool, orgs: list[dict[str, Any]]) -> None:
    held = _Held(by_org=by_org, orgs=orgs)
    _with_a_copy_whose_visit_fails(held)
    with pytest.raises(ValueError, match="no organisation"):
        await held.by_sweep()
    assert held.row("copy-000")["extractionStatus"] == "COMPLETED"
    assert [job["recordIds"] for job in held.producer.jobs()] == [["copy-run"]]
    assert held.row("copy-bad")["classifyOwedDueAt"] > held.world.clock.now_ms
