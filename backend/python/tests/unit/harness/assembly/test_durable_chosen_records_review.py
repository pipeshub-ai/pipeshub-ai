"""A durable run reviews what a knowledge search finds the way the chat route does.

* The records chosen earlier in the conversation (``RunContext.chosen_record_ids``) reach the run's tool state and make
  its review strict; a set that could not be derived (``chosen_records_unavailable``) leaves the run as it is with no
  choice, and its answer carries the notice once (the presenter adds it, so the state is not marked).
* A failing review in such a run drops the call's results, so the copies a person did not choose are never shown.
* The knowledge search the run makes before it asks a question (the grounding probe) is reviewed too, as the model's
  own search is, because the records it finds are offered as options.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.harness.assembly.context import RunContext
from app.harness.assembly.grounding_gate import GroundingGate
from app.harness.assembly.tool_environment import build_tool_environment
from app.modules.retrieval.chosen_records import chosen_records_unavailable
from app.modules.retrieval.retrieved_review import (
    RetrievalReview,
    RetrievedResults,
    review_call,
    review_deadline,
)
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort
from tests.support.bound_org import bind_test_org
from tests.support.retrieved_review_world import BUILDER, Rec, Rendering, World
from tests.support.review_seam import ReviewClock, stamped

from . import world as w


@pytest.fixture(autouse=True)
def _review_clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    """Reviews run on a clock the test drives: a call waits for its deadline without really waiting."""
    return ReviewClock().install(monkeypatch)


if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[None]:
    yield from bind_test_org(w.ORG)


@pytest.fixture(autouse=True)
def _plain_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TARGETED_RETRIEVAL", "false")


def _spec(*, chosen: list[str] | None = None, unavailable: bool | None = None, child: bool = False) -> Any:  # noqa: ANN401
    from harness_core.contracts import dump_contract, validate_contract
    from harness_core.contracts.generated.run_spec import RunSpec

    raw: dict[str, Any] = dump_contract(w.pinned_spec(tool_ids=[], kb=[]))
    extension = dict(raw["extensions"]["x.pipeshub"])
    if chosen is not None:
        extension["chosenRecordIds"] = chosen
    if unavailable is not None:
        extension["chosenRecordsUnavailable"] = unavailable
    raw["extensions"] = {"x.pipeshub": extension}
    if child:
        raw["runKind"] = "child"
    return validate_contract(RunSpec, raw)


async def _tool_state(spec: Any) -> dict[str, Any]:  # noqa: ANN401
    run = RunContext.from_claim(w.claim(spec))
    services = w.Services(agent=w.agent_doc(knowledge=[]))
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    model = await w.model_factory(port)(run, services)
    with patch("app.modules.demo_data.chat.org_real_data_state", AsyncMock(return_value=False)):
        env = await build_tool_environment(run, services, model)
    return env.context.tool_state


@pytest.mark.asyncio
async def test_a_run_with_chosen_records_keeps_them_and_reviews_strictly() -> None:
    state = await _tool_state(_spec(chosen=["rec-b", "rec-a", "rec-a"]))
    assert state["chosen_record_ids"] == ("rec-a", "rec-b")
    assert state["review_strict"] is True
    assert not chosen_records_unavailable(state)


@pytest.mark.asyncio
async def test_a_child_run_carries_the_chosen_records_into_its_own_review() -> None:
    state = await _tool_state(_spec(chosen=["rec-a"], child=True))
    assert state["chosen_record_ids"] == ("rec-a",) and state["review_strict"] is True


@pytest.mark.asyncio
async def test_a_run_with_no_chosen_records_is_not_strict() -> None:
    state = await _tool_state(_spec())
    assert state["chosen_record_ids"] == ()
    assert state["review_strict"] is False


@pytest.mark.asyncio
async def test_a_run_whose_chosen_records_could_not_be_derived_is_not_strict_and_not_told_twice() -> None:
    state = await _tool_state(_spec(unavailable=True))
    assert state["chosen_record_ids"] == () and state["review_strict"] is False
    # The presenter ends the run's own answer with the notice; a marked state would have the finalizer add it as well.
    assert not chosen_records_unavailable(state)


@pytest.mark.asyncio
async def test_a_failing_review_in_a_run_with_chosen_records_drops_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """The copies a person did not choose are not shown when the review that would have kept only the chosen one
    fails: the call's results are dropped with the notice. The same failure in a run with no choice is plain."""
    world = World({"v1": Rec("v1", ("r-chosen", "r-other"), score=0.9)})

    async def failing(context: Any, call_id: str, results: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("review is down")

    monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
    monkeypatch.setattr(edition_services, "review_retrieved", stamped(failing))
    strict = await _tool_state(_spec(chosen=["r-chosen"]))
    plain = await _tool_state(_spec())
    admission = _admitting(world)
    results = RetrievedResults(ranked=("v1",), admission=admission, cited={"v1": "r-other"})  # type: ignore[arg-type]
    dropped = await review_call(strict, "c1", results, review_deadline(strict))
    assert dropped.dropped is True and dropped.notice
    assert (await review_call(plain, "c1", results, review_deadline(plain))).dropped is False


def _admitting(world: World) -> Any:  # noqa: ANN401
    from app.modules.retrieval.retrieved_review import ReviewAdmission
    from tests.support.retrieved_review_world import _Admission  # pyright: ignore[reportPrivateUsage]

    return ReviewAdmission([_Admission(world, {})], {})


# --- the grounding probe ---------------------------------------------------------------------------------------


def _gate(world: World, tool_state: dict[str, Any]) -> GroundingGate:
    chat = SimpleNamespace(
        setup=SimpleNamespace(query_info={"filters": {"apps": ["app-1"], "kb": []}}, blob_store=MagicMock()),
        retrieval_service=SimpleNamespace(search_with_filters=world.search_with_filters),
        graph_provider=AsyncMock(),
        policy=SimpleNamespace(has_knowledge=True),
    )
    context = SimpleNamespace(org_id="o1", user_id="u1", user_info={}, tool_state=tool_state)
    return GroundingGate(
        SimpleNamespace(), context, chat, SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None),  # type: ignore[arg-type]
    )


def _world() -> World:
    return World({
        "v0": Rec("v0", ("r-v0",), score=0.9),
        "v_old": Rec("v_old", ("r-old1", "r-old2"), score=0.8),
    })


async def _probe(world: World, tool_state: dict[str, Any]) -> Any:  # noqa: ANN401
    with Rendering(), patch(f"{BUILDER}.enrich_virtual_record_id_to_result_with_fk_children", new=AsyncMock()):
        return await _gate(world, tool_state)._probe("the subject")  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_the_probe_a_run_makes_before_asking_is_reviewed(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[RetrievedResults] = []

    async def drop_old(context: Any, call_id: str, results: RetrievedResults) -> Any:  # noqa: ANN401
        asked.append(results)
        return RetrievalReview(keep_vrids=frozenset(v for v in results.vrids if v != "v_old"))

    monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
    monkeypatch.setattr(edition_services, "review_retrieved", stamped(drop_old))
    found = await _probe(_world(), {"org_id": "o1"})
    assert len(asked) == 1
    assert {u["virtual_record_id"] for u in found.final_results} == {"v0"}


@pytest.mark.asyncio
async def test_the_probe_of_a_run_with_chosen_records_shows_nothing_when_the_review_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing(context: Any, call_id: str, results: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("review is down")

    monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
    monkeypatch.setattr(edition_services, "review_retrieved", stamped(failing))
    found = await _probe(_world(), {"org_id": "o1", "review_strict": True, "chosen_record_ids": ("r-old1",)})
    assert "v_old" not in {u.get("virtual_record_id") for u in found.final_results}
    assert not found.final_results


@pytest.mark.asyncio
async def test_what_the_probes_review_notes_does_not_reach_the_runs_state(monkeypatch: pytest.MonkeyPatch) -> None:
    async def disclosing(context: Any, call_id: str, results: RetrievedResults) -> Any:  # noqa: ANN401
        await results.admission.admit(["v_old"])
        return RetrievalReview(disclose=("r-old2",))

    monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
    monkeypatch.setattr(edition_services, "review_retrieved", stamped(disclosing))
    state: dict[str, Any] = {"org_id": "o1"}
    await _probe(_world(), state)
    assert "review_disclosed" not in state



@pytest.mark.asyncio
async def test_a_probe_whose_strict_review_failed_is_a_failed_search_and_the_run_carries_the_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dropped results are not an absence: the run must not ask "couldn't find anything", and its answer carries
    the notice a failed review owes, as the model's own search would have it."""
    async def failing(context: Any, call_id: str, results: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("review is down")

    monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
    monkeypatch.setattr(edition_services, "review_retrieved", stamped(failing))
    state: dict[str, Any] = {"org_id": "o1", "review_strict": True, "chosen_record_ids": ("r-old1",)}
    with Rendering(), patch(f"{BUILDER}.enrich_virtual_record_id_to_result_with_fk_children", new=AsyncMock()):
        hits, searches, failed = await _gate(_world(), state)._knowledge("the subject", None, probe=True)  # pyright: ignore[reportPrivateUsage]
    assert (hits, searches, failed) == ([], 1, True)
    assert state.get("review_notice_due") is True


@pytest.mark.asyncio
async def test_the_agent_search_probe_keeps_the_notice_its_failed_review_owes_and_counts_as_failed() -> None:
    """The probe through the agent's own search tool puts the run's state back after it; a failed review's notice is
    not part of what is put back, and the dropped results are no absence."""

    class _Search:
        async def execute(self, **_: Any) -> Any:  # noqa: ANN401
            state["review_notice_due"] = True  # what a strict review that failed notes on the request
            state["final_results"] = []
            return SimpleNamespace(success=True)

    registry = SimpleNamespace(has=lambda name: True, resolve_by_name=lambda name: _Search())
    state: dict[str, Any] = {"org_id": "o1", "review_strict": True}
    context = SimpleNamespace(org_id="o1", user_id="u1", user_info={}, tool_state=state)
    gate = GroundingGate(
        SimpleNamespace(), context, None, SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None),  # type: ignore[arg-type]
        registry=registry, offered=["knowledgegraph__search"],  # type: ignore[arg-type]
    )
    hits, searches, failed = await gate._knowledge("the subject", None, probe=True)  # pyright: ignore[reportPrivateUsage]
    assert (hits, searches, failed) == ([], 1, True)
    assert state.get("review_notice_due") is True
    assert "final_results" not in state
