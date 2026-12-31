"""What the record API says about a stage: never the exception text its state keeps, always a sentence for a person."""

from unittest.mock import AsyncMock

import pytest

from app.ai_mode.errors import AI_MODE_NOT_UNDERSTOOD, AI_MODE_UNREADABLE
from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.models import (
    Priority,
    StageJob,
    StageResult,
    StageState,
    StageStateSummary,
)
from app.modules.pipeline.pause_budget import (
    PauseLimits,
    PauseState,
    Verdict,
    fail_reason,
    parked_reason,
    shared_refusal_reason,
)
from app.modules.pipeline.policy import NOT_APPLICABLE, ai_mode_reason
from app.modules.pipeline.stage_reasons import (
    ENTITIES_FAILED,
    ENTITIES_TOO_LARGE,
    MODEL_ACCESS_REFUSED,
    STAGE_FAILED,
)
from app.modules.pipeline.stages.classify import ClassifyStage
from app.modules.pipeline.state import stage_summaries
from app.services.base_client import ServiceUnavailableError
from app.services.resource_governor.models import ParseTier
from app.utils.llm import AI_SETTINGS_UNREADABLE, LLMUnavailableError
from app.utils.user_errors import (
    ENRICHMENT_CONTENT_FILTERED,
    ENRICHMENT_FAILED,
    ENRICHMENT_TOO_LARGE,
)

RAW = "ConnectError: [Errno 111] refused by db.internal.example:7687"
PROVIDER = "ChatModel:some-model@llm.internal.example"
AGAIN = "PipesHub will try again automatically."
MODEL_DOWN = f"The AI model provider is not available right now. {AGAIN}"
SETTINGS_DOWN = f"The workspace's AI settings can't be read right now. {AGAIN}"


def _job(stage: str = "classify") -> StageJob:
    return StageJob(
        stage=stage, stage_version=1, org_id="org-1", virtual_record_id="vr-1", rev="rev-a", record_ids=("rec-1",),
        connector_id="conn-1", tier=ParseTier.LIGHT, priority=Priority.BULK, trigger="embed", text_digest="t",
        blocks_digest="b", text_chars=10, has_tables=False, has_images=False,
    )


def _told(status: ProgressStatus, reason: str | None, stage: str = "classify") -> str | None:
    return StageStateSummary.of(StageState.from_job(_job(stage), status, now_ms=5, reason=reason)).reason


@pytest.mark.parametrize(("reason", "told"), [
    (f"Model provider unavailable: {RAW}", MODEL_DOWN),
    ("Named-entity model provider unavailable; saved what was found", MODEL_DOWN),
    (parked_reason(PauseState(since_ms=0, sends=3), PauseLimits(), PROVIDER), MODEL_DOWN),
    (f"Extraction service unavailable: {RAW}", f"PipesHub's extraction service is not available right now. {AGAIN}"),
    (f"Extraction service failed: {RAW}", f"PipesHub's extraction service is not available right now. {AGAIN}"),
    (f"Entity resolution deferred: {RAW}", f"PipesHub's vector or graph database is not available right now. {AGAIN}"),
    (f"Classification deferred: {AI_SETTINGS_UNREADABLE}", SETTINGS_DOWN),
    (AI_MODE_UNREADABLE, SETTINGS_DOWN),
    (StageResult.paused_for_budget().reason, f"The AI model's usage limit has been reached. {AGAIN}"),
    (RAW, f"This step hit a temporary problem. {AGAIN}"),
])
@pytest.mark.parametrize("status", [ProgressStatus.PAUSED, ProgressStatus.QUEUED])
def test_a_waiting_stage_names_what_it_waits_for(status: ProgressStatus, reason: str, told: str) -> None:
    assert _told(status, reason) == told


@pytest.mark.parametrize(("stage", "told"), [
    ("classify", ENRICHMENT_FAILED), ("entities", ENTITIES_FAILED), ("other", STAGE_FAILED),
])
def test_a_failed_stage_hides_its_internal_error(stage: str, told: str) -> None:
    assert _told(ProgressStatus.FAILED, f"Stage job discarded after 5 attempt(s): {RAW}", stage) == told


@pytest.mark.parametrize("reason", [
    ENRICHMENT_TOO_LARGE, ENRICHMENT_CONTENT_FILTERED, ENTITIES_TOO_LARGE, AI_MODE_NOT_UNDERSTOOD,
    shared_refusal_reason(), MODEL_ACCESS_REFUSED,
])
def test_a_failure_written_for_people_is_kept(reason: str) -> None:
    assert _told(ProgressStatus.FAILED, reason) == reason


def test_a_refused_model_is_told_without_the_error_behind_it() -> None:
    assert _told(ProgressStatus.FAILED, f"{MODEL_ACCESS_REFUSED} ({RAW})") == MODEL_ACCESS_REFUSED


@pytest.mark.parametrize(("verdict", "charged", "waited_for"), [
    (Verdict.FAIL_WALL, 0, None),
    (Verdict.FAIL_WALL, 0, "model budget"),
    (Verdict.FAIL_WALL, 0, "vector or graph database"),
    (Verdict.FAIL_ABSOLUTE, 0, None),
    (Verdict.FAIL_ABSOLUTE, 3, None),
    (Verdict.FAIL_CHARGED, 3, None),
])
def test_a_spent_budget_is_told_without_the_model_host_or_the_last_error(
    verdict: Verdict, charged: int, waited_for: str | None
) -> None:
    state, limits = PauseState(since_ms=0, sends=3, charged=charged), PauseLimits()
    kept = fail_reason(verdict, state, limits, PROVIDER, waited_for=waited_for)

    told = _told(ProgressStatus.FAILED, f"{kept} Last status: {RAW}")

    assert told == fail_reason(verdict, state, limits, waited_for=waited_for)


@pytest.mark.parametrize("reason", [NOT_APPLICABLE, "nothing to classify", ai_mode_reason(["classify"])])
def test_a_skip_keeps_its_reason(reason: str) -> None:
    assert _told(ProgressStatus.SKIPPED, reason) == reason


def test_a_completed_stage_keeps_only_the_steps_the_ai_mode_turned_off() -> None:
    off = ai_mode_reason(["table_llm"])
    assert _told(ProgressStatus.COMPLETED, off) == off
    assert _told(ProgressStatus.COMPLETED, RAW) is None


@pytest.mark.parametrize("reason", [None, "", "  "])
def test_a_stage_with_nothing_to_say_has_no_reason(reason: str | None) -> None:
    assert _told(ProgressStatus.FAILED, reason) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "told"), [
    (LLMUnavailableError(RAW, provider=PROVIDER), MODEL_DOWN),
    (ServiceUnavailableError(RAW), f"PipesHub's extraction service is not available right now. {AGAIN}"),
])
async def test_an_outage_during_classification_is_told_plainly_and_kept_in_full(error: Exception, told: str) -> None:
    io = AsyncMock()
    io.current_record_ids.return_value = ["rec-1"]
    io.classify.side_effect = error
    result = await ClassifyStage().run(_job(), io)
    state = StageState.from_job(_job(), ProgressStatus.PAUSED, now_ms=5, reason=result.reason)
    document = state.model_dump(mode="json", by_alias=True)
    document["id"] = document.pop("key")
    graph = AsyncMock()
    graph.stage_states_for_revision.return_value = [document]

    [summary] = await stage_summaries(graph, "vr-1", "rev-a")

    assert RAW in (result.reason or "")
    assert (summary.status, summary.reason) == (ProgressStatus.PAUSED, told)
