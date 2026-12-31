"""The records chosen for a conversation (``x.pipeshub.chosenRecordIds``) on a run's context.

Node derives the set on the server and pins it on a run's spec and, unchanged, on every durable child run's spec.
This worker exposes it as ``RunContext.chosen_record_ids`` so a reader can check the ids again through the run's own
record access. Nothing here widens what the run may read, and a spec without the field gives an empty set.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from app.harness.assembly.context import RunContext
from app.harness.contracts.generated.pipeshub.enums import KNOWN_WORKER_FEATURES
from app.harness.contracts.generated.pipeshub.run_spec import (
    PipeshubRunSpecExtension,
    WorkerFeature,
)
from app.harness.worker.capabilities import PIPESHUB_FEATURES
from harness_core.contracts import dump_contract, validate_contract
from harness_core.contracts.generated.run_spec import RunSpec

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

CHOSEN = ["rec-a", "rec-b"]


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


def _spec(chosen: list[str] | None = None, *, child: bool = False) -> RunSpec:
    """The pinned spec with the field set (a root's, or with ``child`` a durable child run's)."""
    base = w.pinned_spec(tool_ids=[], kb=[])
    raw: dict[str, Any] = dump_contract(base)
    extension = dict(raw["extensions"]["x.pipeshub"])
    if chosen is not None:
        extension["chosenRecordIds"] = chosen
    raw["extensions"] = {"x.pipeshub": extension}
    if child:
        raw["runKind"] = "child"
    return validate_contract(RunSpec, raw)


def test_the_run_context_exposes_the_chosen_records() -> None:
    assert RunContext.from_claim(w.claim(_spec(CHOSEN))).chosen_record_ids == tuple(CHOSEN)


def test_a_durable_child_run_exposes_the_set_its_spec_carries() -> None:
    assert RunContext.from_claim(w.claim(_spec(CHOSEN, child=True))).chosen_record_ids == tuple(CHOSEN)


def test_a_spec_without_the_field_gives_an_empty_set() -> None:
    assert RunContext.from_claim(w.claim(_spec())).chosen_record_ids == ()
    assert RunContext.from_claim(w.claim(_spec(child=True))).chosen_record_ids == ()


def test_the_set_is_immutable_on_the_context() -> None:
    run = RunContext.from_claim(w.claim(_spec(CHOSEN)))
    with pytest.raises((ValidationError, TypeError, AttributeError)):
        run.chosen_record_ids = ("rec-z",)  # type: ignore[misc]


def test_the_contract_round_trips_the_field_by_its_wire_name() -> None:
    ext = PipeshubRunSpecExtension.model_validate(
        {**dump_contract(_spec())["extensions"]["x.pipeshub"], "chosenRecordIds": CHOSEN}
    )
    assert [i.root for i in ext.chosen_record_ids or ()] == CHOSEN
    assert dump_contract(ext)["chosenRecordIds"] == CHOSEN
    assert "chosenRecordIds" not in dump_contract(PipeshubRunSpecExtension.model_validate(dump_contract(_spec())["extensions"]["x.pipeshub"]))


@pytest.mark.parametrize("refused", [[], ["has space"], [""], [f"r{i}" for i in range(201)]])
def test_the_contract_refuses_a_set_it_must_not_hold(refused: list[str]) -> None:
    raw = {**dump_contract(_spec())["extensions"]["x.pipeshub"], "chosenRecordIds": refused}
    with pytest.raises(ValidationError):
        _ = PipeshubRunSpecExtension.model_validate(raw)


def test_this_worker_advertises_the_feature_the_contract_names() -> None:
    assert "chosen_records" in PIPESHUB_FEATURES
    assert "chosen_records" in KNOWN_WORKER_FEATURES
    assert WorkerFeature.model_validate("chosen_records").root == "chosen_records"
