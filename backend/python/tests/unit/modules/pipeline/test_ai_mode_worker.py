"""The stage worker reads the org's AI mode again before it runs a stage.

Jobs queued under cloud may be delivered after the org went Private: they end SKIPPED with the mode's reason and never
reach the model. A mode that cannot be read pauses the job (nothing sent, no attempt spent); a mode this release does
not know fails it with the reason an admin can act on.
"""

from __future__ import annotations

import contextlib
import logging

import pytest

from app.ai_mode.errors import AI_MODE_NOT_UNDERSTOOD
from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.ai_mode import CLASSIFY
from app.modules.pipeline.policy import parse_ai_mode_reason
from app.modules.pipeline.worker import StageJobHandler, StagePaused
from tests.support import stage_worker_harness as _harness
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate
from tests.unit.modules.pipeline.fakes import StubIO


def _harness_with_gate(config: FakeAiConfig) -> _harness.WorkerHarness:
    h = _harness.WorkerHarness()
    gate = use_gate(config)
    h.handler = StageJobHandler(
        h.registry, h.states, h.headlines, h.coordinator, StubIO,
        logger=logging.getLogger("t"), worker_id="w1", clock_ms=h.clock, policy_for=gate.pipeline_policy,
    )
    return h


async def test_a_job_queued_under_cloud_is_skipped_once_the_org_is_cpu() -> None:
    h, job = _harness_with_gate(FakeAiConfig("cpu")), _harness.make_job()
    h.seed(job)
    await h.deliver(job)
    assert h.stage.runs == 0
    state = h.state(job)
    assert state.status is ProgressStatus.SKIPPED
    assert parse_ai_mode_reason(state.reason) == (CLASSIFY,)
    # The record's extraction status says why; successors still run.
    assert h.headlines.writes[-1][2] is ProgressStatus.SKIPPED
    assert parse_ai_mode_reason(h.headlines.writes[-1][4]) == (CLASSIFY,)
    assert len(h.producer.jobs("pipeline.summary-embed")) == 1


async def test_cloud_runs_the_stage_as_today() -> None:
    h, job = _harness_with_gate(FakeAiConfig("cloud")), _harness.make_job()
    h.seed(job)
    await h.deliver(job)
    assert h.stage.runs == 1
    assert h.state(job).status is ProgressStatus.COMPLETED


async def test_unreadable_settings_pause_the_job_and_send_nothing() -> None:
    config = FakeAiConfig(None)
    config.fail = ConnectionError("store down")
    h, job = _harness_with_gate(config), _harness.make_job()
    h.seed(job)
    with pytest.raises(StagePaused):
        await h.deliver(job)
    assert h.stage.runs == 0
    assert h.state(job).status is not ProgressStatus.COMPLETED


async def test_an_unknown_mode_fails_the_job_with_the_admin_reason() -> None:
    h, job = _harness_with_gate(FakeAiConfig("a-mode-from-a-newer-release")), _harness.make_job()
    h.seed(job)
    with contextlib.suppress(Exception):
        await h.deliver(job)
    assert h.stage.runs == 0
    state = h.state(job)
    assert state.status is ProgressStatus.FAILED
    assert state.reason == AI_MODE_NOT_UNDERSTOOD


async def test_a_spent_budget_on_a_stage_the_mode_turned_off_is_skipped_not_failed(monkeypatch) -> None:
    """The org went cpu while the job sat out its pause budget: no model call either way, and the stage ends as the
    mode says (SKIPPED with its reason), as one with budget left does."""
    h, job = _harness_with_gate(FakeAiConfig("cpu")), _harness.make_job()
    h.seed(job)

    async def spent(state: object) -> tuple[None, tuple[None, str]]:
        return None, (None, "The pause budget is spent.")

    monkeypatch.setattr(h.handler, "_budget_before_run", lambda _job, state: spent(state))
    await h.deliver(job)

    assert h.stage.runs == 0
    state = h.state(job)
    assert state.status is ProgressStatus.SKIPPED
    assert parse_ai_mode_reason(state.reason) == (CLASSIFY,)
