"""The marker that the records chosen for a conversation could not be derived (``x.pipeshub.chosenRecordsUnavailable``).

Node pins it where the set would be (and on every durable child run's spec) when its source failed or answered something
the contract refuses. This worker exposes it as ``RunContext.chosen_records_unavailable``: the run has no set, nothing is
filtered by one, and the run's own answer (not a child's) ends with the neutral notice. A spec without the marker, and a
run whose set was derived or is empty, answer exactly as before.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from app.agents.agent_loop import respond
from app.harness.assembly.context import RunContext
from app.harness.contracts.generated.pipeshub.run_spec import PipeshubRunSpecExtension
from app.harness.presentation import PipesHubPresenter
from app.modules.retrieval.chosen_records import (
    DEFAULT_CHOSEN_RECORDS_NOTICE,
    register_chosen_records_notice,
)
from harness_core.contracts import dump_contract, validate_contract
from harness_core.contracts.generated.run_spec import RunSpec
from harness_core.kernel.durable.ports import RunEnding
from harness_core.tools.registry import ToolRegistry

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

NOTICE = "An earlier choice could not be loaded for this answer."


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


@pytest.fixture(autouse=True)
def _default_notice() -> Iterator[None]:
    register_chosen_records_notice(DEFAULT_CHOSEN_RECORDS_NOTICE)
    yield
    register_chosen_records_notice(DEFAULT_CHOSEN_RECORDS_NOTICE)


def _spec(*, unavailable: bool | None = None, chosen: list[str] | None = None, child: bool = False) -> RunSpec:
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


def test_the_run_context_exposes_the_marker_with_no_set() -> None:
    run = RunContext.from_claim(w.claim(_spec(unavailable=True)))
    assert run.chosen_records_unavailable is True
    assert run.chosen_record_ids == ()


def test_a_durable_child_run_exposes_the_marker_its_spec_carries() -> None:
    assert RunContext.from_claim(w.claim(_spec(unavailable=True, child=True))).chosen_records_unavailable is True


def test_a_spec_without_the_marker_is_not_marked_and_a_set_is_not_a_failure() -> None:
    assert RunContext.from_claim(w.claim(_spec())).chosen_records_unavailable is False
    derived = RunContext.from_claim(w.claim(_spec(chosen=["rec-a"])))
    assert derived.chosen_records_unavailable is False and derived.chosen_record_ids == ("rec-a",)


def test_the_contract_round_trips_the_marker_by_its_wire_name_and_it_only_says_true() -> None:
    base = dump_contract(_spec())["extensions"]["x.pipeshub"]
    ext = PipeshubRunSpecExtension.model_validate({**base, "chosenRecordsUnavailable": True})
    assert ext.chosen_records_unavailable is True
    assert dump_contract(ext)["chosenRecordsUnavailable"] is True
    assert "chosenRecordsUnavailable" not in dump_contract(PipeshubRunSpecExtension.model_validate(base))
    for refused in (False, "false", 0):
        with pytest.raises(ValidationError):
            _ = PipeshubRunSpecExtension.model_validate({**base, "chosenRecordsUnavailable": refused})


# ---- the run's answer ----


@pytest.fixture
def finalizer(monkeypatch: pytest.MonkeyPatch) -> None:
    class Finalizer:
        def __init__(self, context: Any, *_args: Any) -> None:  # noqa: ANN401
            self._context = context

        async def run(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
            collector = self._context.transcript_collector
            return {"answer": kwargs["agent_output"], "parts": collector.parts, "citations": []}

    monkeypatch.setattr(respond, "AnswerFinalizer", Finalizer)


def _presenter(**kwargs: Any) -> PipesHubPresenter:  # noqa: ANN401
    context = SimpleNamespace(tool_state={}, root_agent_spec=None, conversation_id=None, run_id="run-1")
    return PipesHubPresenter(context, ToolRegistry(), **kwargs)


async def _finalized(ending: RunEnding, **kwargs: Any) -> tuple[dict[str, Any], list[Any]]:  # noqa: ANN401
    events = await _presenter(**kwargs).finalize(ending)
    [event] = [e for e in events if e.type == "x.pipeshub.answer.finalized"]
    return dict(event.data), events


ANSWERED = RunEnding(outcome="answered", texts=("Let me look.", "The answer."), answer="The answer.")


@pytest.mark.usefixtures("finalizer")
async def test_a_run_whose_choice_could_not_be_loaded_ends_its_answer_with_the_notice() -> None:
    data, _ = await _finalized(ANSWERED, chosen_records_unavailable=True)
    assert data["answer"] == f"The answer.\n\n{NOTICE}"
    assert data["partTexts"][-1] == f"The answer.\n\n{NOTICE}"


@pytest.mark.usefixtures("finalizer")
async def test_the_default_run_answers_byte_identically() -> None:
    plain, plain_events = await _finalized(ANSWERED)
    default, default_events = await _finalized(ANSWERED, chosen_records_unavailable=False)
    assert default == plain and [dict(e.data) for e in default_events] == [dict(e.data) for e in plain_events]
    assert NOTICE not in str(plain)


@pytest.mark.usefixtures("finalizer")
async def test_a_replaced_notice_is_the_one_shown() -> None:
    register_chosen_records_notice("Another sentence.")
    data, _ = await _finalized(ANSWERED, chosen_records_unavailable=True)
    assert data["answer"] == "The answer.\n\nAnother sentence."


@pytest.mark.usefixtures("finalizer")
async def test_a_run_that_did_not_answer_carries_no_notice() -> None:
    data, _ = await _finalized(RunEnding(outcome="stopped", texts=("Let me look.",)), chosen_records_unavailable=True)
    assert NOTICE not in str(data)


async def _assembled_presenter(spec: RunSpec) -> Any:  # noqa: ANN401
    """The presenter an assembled run answers with."""
    from app.harness.assembly.assembler import PipesHubRuntimeAssembler
    from harness_core.testing import ModelScript, ScriptedModel
    from harness_core.testing.durable import ScriptedModelPort

    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[])))
    runtime = await PipesHubRuntimeAssembler(w.Services(), model_factory=w.model_factory(port)).build(w.claim(spec))
    return runtime.presenter


async def test_an_assembled_root_run_gives_the_notice_and_a_child_run_does_not() -> None:
    """A child's answer goes to its parent: the root run (which carries the same marker) is the one that says it."""
    root = await _assembled_presenter(_spec(unavailable=True))
    child = await _assembled_presenter(_spec(unavailable=True, child=True))
    assert root._chosen_records_unavailable is True, "control: the root run is marked"
    assert child._chosen_records_unavailable is False
