"""P4.5 P45-2: the time a durable run's prompt shows is fixed for the run (EV4: 0% cache reads with the flag off)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.harness.assembly.context import RunContext
from tests.contracts import test_durable_goldens as goldens
from tests.contracts.test_durable_goldens import AGENT_SCENARIOS, run_durably

from . import world as w

if TYPE_CHECKING:
    from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

ADMITTED = 1_791_244_800_000  # 2026-10-06T00:00:00Z


def _run(**kwargs: object) -> RunContext:
    return RunContext.from_claim(w.claim(w.pinned_spec(tool_ids=[], kb=[]), **kwargs))  # type: ignore[arg-type]


def test_p45_2_a_client_time_is_shown_as_today() -> None:
    run = _run(current_time="2026-10-06T09:15:00+02:00", created_at=ADMITTED)
    assert run.prompt_time == "2026-10-06T09:15:00+02:00"


def test_p45_2_a_time_zone_without_a_client_time_shows_the_admission_time() -> None:
    run = _run(timezone="Europe/Berlin", created_at=ADMITTED)
    assert run.prompt_time == "2026-10-06T00:00:00Z"
    assert _run(timezone="Europe/Berlin", created_at=ADMITTED).prompt_time == run.prompt_time


def test_p45_2_no_time_zone_and_no_client_time_shows_no_time_as_today() -> None:
    assert _run(timezone=None, created_at=ADMITTED).prompt_time is None


def test_an_engine_is_told_the_admission_time_when_the_client_gave_no_time_and_no_zone() -> None:
    assert _run(timezone=None, created_at=ADMITTED).engine_time == "2026-10-06T00:00:00Z"
    told = _run(current_time="2026-10-06T09:15:00+02:00", created_at=ADMITTED)
    assert told.engine_time == told.prompt_time == "2026-10-06T09:15:00+02:00"


async def test_p45_2_every_turn_of_a_run_sends_the_same_system_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HARNESS_CONTEXT_COMPILER", raising=False)
    scenario = next(s for s in AGENT_SCENARIOS if s.name == "agent_quick_tool_call")
    transports: list[ScriptedTransport] = []
    _ = await run_durably(scenario, transports=transports)
    systems = [c["system"] for c in transports[0].calls]
    assert len(systems) >= 2
    assert len(set(systems)) == 1
    # The golden world admits its runs at epoch 0 with a time zone and no client time.
    assert "**Current time**: 1970-01-01T00:00:00Z" in systems[0]


def test_the_day_a_run_was_admitted_is_read_from_its_admission_time() -> None:
    assert _run(timezone=None, created_at=ADMITTED - 1).admitted_on == "2026-10-05"
    assert _run(timezone=None, created_at=ADMITTED).admitted_on == "2026-10-06"


async def _systems_after_a_crash(
    monkeypatch: pytest.MonkeyPatch, crash_at: str, name: str
) -> list[str]:
    """The system prompt of every model call of a run whose client gave neither a time nor a zone and whose first
    worker died at ``crash_at``. Each reading of the clock is a day later than the one before."""
    days = iter(range(5, 28))
    monkeypatch.setattr(
        "app.utils.time_conversion._utc_reference_now_iso", lambda: f"2026-10-{next(days):02d}T23:59:00Z"
    )
    attach = goldens._Attach
    monkeypatch.setattr(goldens, "_Attach", lambda *a, **kw: attach(*a, **{**kw, "timezone": None}))
    scenario = next(s for s in goldens.SCENARIOS if s.name == name)
    transports: list[ScriptedTransport] = []
    _ = await run_durably(scenario, transports=transports, crash_at=crash_at)
    return [str(c["system"]) for c in transports[0].calls]


@pytest.mark.parametrize(
    ("name", "crash_at"),
    [
        ("agent_quick_tool_call", "worker.commit.after_ack"),
        ("agent_quick_tool_call", "worker.model.before_response_commit"),
        ("chat_answer_with_citations", "worker.model.before_response_commit"),
    ],
)
async def test_a_run_resumed_after_midnight_keeps_the_day_it_was_admitted(
    monkeypatch: pytest.MonkeyPatch, name: str, crash_at: str
) -> None:
    systems = await _systems_after_a_crash(monkeypatch, crash_at, name)
    assert len(systems) >= 2
    # The golden world admits its runs at epoch 0.
    assert all("Today (UTC): 1970-01-01" in system for system in systems)
    assert len(set(systems)) == 1


async def test_a_run_whose_first_attempt_showed_no_date_still_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.agent_loop import prompt_builder

    build, built = prompt_builder.build_llm_time_context, 0

    def without_a_date_at_first(**kwargs: str | None) -> str:
        nonlocal built
        built += 1
        return "" if built == 1 else build(**kwargs)

    monkeypatch.setattr(prompt_builder, "build_llm_time_context", without_a_date_at_first)
    systems = await _systems_after_a_crash(
        monkeypatch, "worker.model.before_response_commit", "agent_quick_tool_call"
    )
    assert "Today (UTC)" not in systems[0]
    assert "Today (UTC): 1970-01-01" in systems[-1]
