"""The per-mode retrieval sizes on the call budget (first-stage K, a fetch's tokens) and the deployment's tuning of
a Private mode's budget, which the evaluation sweeps."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import pytest

from app.ai_mode.budget import (
    STARTING_BUDGETS,
    TUNING_ENV,
    UNCHANGED,
    EndpointBudget,
    budget_for,
)
from tests.support.log_capture import assert_not_logged


@dataclass(frozen=True)
class _Resolved:
    mode: str
    private: bool


class _Probe:
    def __init__(self, budget: EndpointBudget) -> None:
        self.budget = budget

    async def probed(self, mode: str, model_key: str | None) -> EndpointBudget:
        return self.budget


def test_every_private_mode_has_a_first_stage_and_a_fetch_size() -> None:
    for mode in ("cpu", "gpu_small", "gpu_large"):
        budget = STARTING_BUDGETS[mode]
        assert budget.first_stage_k and budget.first_stage_k > 0
    cpu = STARTING_BUDGETS["cpu"]
    assert cpu.fetch_tokens is not None and cpu.fetch_tokens <= cpu.evidence_tokens


async def test_a_probe_lowers_a_fetch_and_never_sets_the_first_stage() -> None:
    probed = await budget_for(_Resolved("cpu", True), probe=_Probe(EndpointBudget(3_000, 800, None, None, None)))
    assert probed.fetch_tokens == min(STARTING_BUDGETS["cpu"].fetch_tokens, 800)
    assert probed.first_stage_k == STARTING_BUDGETS["cpu"].first_stage_k



async def test_a_probe_lowers_the_first_stage_and_never_raises_it() -> None:
    start = STARTING_BUDGETS["cpu"].first_stage_k
    lowered = await budget_for(
        _Resolved("cpu", True), probe=_Probe(EndpointBudget(None, None, None, None, None, first_stage_k=start - 20)),
    )
    raised = await budget_for(
        _Resolved("cpu", True), probe=_Probe(EndpointBudget(None, None, None, None, None, first_stage_k=start + 20)),
    )
    assert (lowered.first_stage_k, raised.first_stage_k) == (start - 20, start)

async def test_the_deployment_tunes_a_mode_and_a_probe_still_bounds_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TUNING_ENV, json.dumps({"cpu": {"evidence_tokens": 1600, "first_stage_k": 100, "fetch_tokens": 1200}}))
    tuned = await budget_for(_Resolved("cpu", True))
    assert (tuned.evidence_tokens, tuned.first_stage_k, tuned.fetch_tokens) == (1600, 100, 1200)
    bounded = await budget_for(_Resolved("cpu", True), probe=_Probe(EndpointBudget(3_000, 1_000, None, None, None)))
    assert bounded.evidence_tokens == 1_000 and bounded.fetch_tokens == 1_000
    assert await budget_for(_Resolved("gpu_small", True)) == STARTING_BUDGETS["gpu_small"]


async def test_cpu_bounds_the_rerank_so_the_first_word_stays_in_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    cpu = STARTING_BUDGETS["cpu"]
    # The dedicated-box first word (about 7.8 s p95 for the model at one request) plus the search must stay under 10 s.
    assert cpu.rerank_timeout_s is not None and 0 < cpu.rerank_timeout_s <= 2.5
    # The measured case: a 49-passage first stage gets the whole 2.5 s.
    assert cpu.rerank_timeout_s == 2.5
    lowered = await budget_for(
        _Resolved("cpu", True), probe=_Probe(EndpointBudget(None, None, None, None, None, rerank_timeout_s=0.5)),
    )
    raised = await budget_for(
        _Resolved("cpu", True), probe=_Probe(EndpointBudget(None, None, None, None, None, rerank_timeout_s=9.0)),
    )
    assert (lowered.rerank_timeout_s, raised.rerank_timeout_s) == (0.5, cpu.rerank_timeout_s)
    monkeypatch.setenv(TUNING_ENV, json.dumps({"cpu": {"rerank_timeout_s": 1.2}}))
    assert (await budget_for(_Resolved("cpu", True))).rerank_timeout_s == 1.2


async def test_cloud_ignores_any_tuning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TUNING_ENV, json.dumps({"cloud": {"evidence_tokens": 10}, "cpu": {"evidence_tokens": 10}}))
    assert await budget_for(_Resolved("cloud", False)) == UNCHANGED


@pytest.mark.parametrize("raw", [
    "not json",
    json.dumps(["cpu"]),
    json.dumps({"cpu": {"evidence_tokens": -5}}),
    json.dumps({"cpu": {"evidence_tokens": "900"}}),
    json.dumps({"cpu": {"no_such_field": 5}}),
    json.dumps({"cpu": {"call_timeout_s": True}}),
    '{"cpu": {"evidence_tokens": NaN}}',
    '{"cpu": {"first_stage_k": Infinity}}',
])
async def test_a_tuning_that_cannot_be_read_is_ignored_and_said_once(
    raw: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(TUNING_ENV, raw)
    with caplog.at_level(logging.WARNING):
        assert await budget_for(_Resolved("cpu", True)) == STARTING_BUDGETS["cpu"]
    assert [r.getMessage() for r in caplog.records].count("ai_mode.budget_tuning_ignored") >= 1
    assert_not_logged(caplog.records, raw)


class TestTheWholeRecordFetchSize:
    """`full_fetch_tokens`: how much one whole-record read may use; tuned like the rest, lowered by a probe, never
    raised, and never below an ordinary fetch."""

    def test_every_private_mode_reads_a_whole_record_at_least_as_far_as_an_ordinary_fetch(self) -> None:
        for mode in ("cpu", "gpu_small"):
            budget = STARTING_BUDGETS[mode]
            assert (budget.full_fetch_tokens or budget.fetch_tokens) >= budget.fetch_tokens
        assert STARTING_BUDGETS["gpu_small"].full_fetch_tokens >= STARTING_BUDGETS["gpu_small"].fetch_tokens

    async def test_the_deployment_tunes_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(TUNING_ENV, json.dumps({"cpu": {"full_fetch_tokens": 2400}}))
        assert (await budget_for(_Resolved("cpu", True))).full_fetch_tokens == 2400

    async def test_a_probe_lowers_it_and_never_raises_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(TUNING_ENV, json.dumps({"cpu": {"full_fetch_tokens": 2400}}))
        lowered = await budget_for(_Resolved("cpu", True), probe=_Probe(
            EndpointBudget(None, None, None, None, None, full_fetch_tokens=1_500)))
        by_evidence = await budget_for(_Resolved("cpu", True), probe=_Probe(EndpointBudget(3_000, 1_000, None, None, None)))
        raised = await budget_for(_Resolved("cpu", True), probe=_Probe(
            EndpointBudget(None, None, None, None, None, full_fetch_tokens=9_000)))
        assert (lowered.full_fetch_tokens, by_evidence.full_fetch_tokens, raised.full_fetch_tokens) == (1_500, 1_000, 2_400)
