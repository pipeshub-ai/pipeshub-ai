"""Prompt-cache counts in the per-call log (``llm_call.end``), the turn log (``agent_turn.end``) and OTel attributes.

A provider that reported its cache counts is logged with them, zeros included. One that reported nothing leaves the
fields out (null): an unknown is never written as a 0, which would read as a cache miss.
"""

from __future__ import annotations

import logging

import pytest

from app.agent_loop_lib.core.messages import UserMessage
from app.agent_loop_lib.core.responses import TokenUsage
from app.agents.agent_loop.protocol.run_usage import UsageLedger
from app.agents.agent_loop.turn_log import AgentRunTiming
from app.agents.agent_loop.usage_transport import UsageReportingTransport
from app.utils.logger import log_record_fields
from app.utils.stage_timer import RunTimer
from harness_core.telemetry import genai
from tests.support.log_capture import logged_line
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

_CACHE_FIELDS = ("cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "tokens_uncached")
_HOUR = TokenUsage(
    input_tokens=1_340, output_tokens=9, cache_read_tokens=1_000, cache_write_tokens=300, cache_write_1h_tokens=200,
    cache_reported=True,
)
_MISS = TokenUsage(input_tokens=500, output_tokens=9, cache_reported=True)
_UNKNOWN = TokenUsage(input_tokens=500, output_tokens=9)


async def _llm_call_end(usage: TokenUsage, caplog: pytest.LogCaptureFixture) -> dict[str, object]:
    with caplog.at_level(logging.DEBUG, logger="app.agents.agent_loop.usage_transport"):
        await UsageReportingTransport(ScriptedTransport().add_text("ok", usage=usage), lambda *_: None).complete(
            [UserMessage(content="hi")],
        )
    record = logged_line(caplog.records, logging.INFO, "llm_call.end")
    return log_record_fields(record)


def assert_cache_fields(fields: dict[str, object], expected: dict[str, int] | None) -> None:
    """``expected=None``: the provider reported nothing, so no cache field is logged."""
    if expected is None:
        assert not set(_CACHE_FIELDS) & fields.keys(), "an unknown cache count must be left out, not logged as 0"
        return
    assert {k: fields.get(k) for k in _CACHE_FIELDS} == expected, "a reported 0 must be logged as 0"


async def test_llm_call_end_logs_reads_writes_the_hour_and_uncached(caplog: pytest.LogCaptureFixture) -> None:
    assert_cache_fields(await _llm_call_end(_HOUR, caplog), {
        "cache_read_tokens": 1_000, "cache_write_tokens": 300, "cache_write_1h_tokens": 200, "tokens_uncached": 40,
    })


async def test_llm_call_end_logs_reported_cache_zeros_even_with_no_token_totals(caplog: pytest.LogCaptureFixture) -> None:
    """A provider that reported its usage, all zeros (Gemini can), reported its cache counts too: they are logged."""
    fields = await _llm_call_end(TokenUsage(cache_reported=True), caplog)
    assert_cache_fields(fields, {
        "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_write_1h_tokens": 0, "tokens_uncached": 0,
    })


async def test_llm_call_end_names_the_model_the_call_was_sent_to(caplog: pytest.LogCaptureFixture) -> None:
    """The line names the model the metrics count the call under: a domain agent's own model where it was sent."""
    with caplog.at_level(logging.DEBUG, logger="app.agents.agent_loop.usage_transport"):
        await UsageReportingTransport(ScriptedTransport().add_text("ok", usage=_HOUR), lambda *_: None).complete(
            [UserMessage(content="hi")], model="claude-override-model",
        )
    record = logged_line(caplog.records, logging.INFO, "llm_call.end")
    assert log_record_fields(record)["model"] == "claude-override-model"


async def test_llm_call_end_logs_a_reported_miss_as_zero(caplog: pytest.LogCaptureFixture) -> None:
    assert_cache_fields(await _llm_call_end(_MISS, caplog), {
        "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_write_1h_tokens": 0, "tokens_uncached": 500,
    })


async def test_llm_call_end_leaves_an_unknown_out(caplog: pytest.LogCaptureFixture) -> None:
    fields = await _llm_call_end(_UNKNOWN, caplog)
    assert fields["tokens_in"] == 500
    assert_cache_fields(fields, None)


def test_mutant_zero_logged_as_null_is_caught() -> None:
    """The old mapping (``cache_read_tokens or None``) dropped a reported miss: the check must catch it."""
    old = {"tokens_in": 500, "cache_read_tokens": _MISS.cache_read_tokens or None}
    with pytest.raises(AssertionError, match="reported 0"):
        assert_cache_fields({k: v for k, v in old.items() if v is not None}, {
            "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_write_1h_tokens": 0, "tokens_uncached": 500,
        })


def _turn_end(caplog: pytest.LogCaptureFixture, *usages: TokenUsage) -> dict[str, object]:
    ledger = UsageLedger()
    for usage in usages:
        ledger.add("main", usage)
    logger = logging.getLogger("tests.cache_turn_log")
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        AgentRunTiming(RunTimer(enabled=False), run_id="run-1", model="m", mode="quick").end(logger, "done", ledger=ledger)
    record = logged_line(caplog.records, logging.INFO, "agent_turn.end")
    return log_record_fields(record)


def test_agent_turn_end_sums_the_reported_calls(caplog: pytest.LogCaptureFixture) -> None:
    fields = _turn_end(caplog, _HOUR, _MISS, _UNKNOWN)
    assert {k: fields.get(k) for k in ("cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens")} == {
        "cache_read_tokens": 1_000, "cache_write_tokens": 300, "cache_write_1h_tokens": 200,
    }


def test_agent_turn_end_leaves_the_cache_out_when_no_call_reported_it(caplog: pytest.LogCaptureFixture) -> None:
    fields = _turn_end(caplog, _UNKNOWN, _UNKNOWN)
    assert fields["tokens_in"] == 1_000
    assert not {"cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens"} & fields.keys()


def test_otel_cache_attributes_follow_what_the_provider_reported() -> None:
    assert genai.usage_attributes(_MISS)[genai.CACHE_READ_INPUT_TOKENS] == 0
    assert genai.usage_attributes(_HOUR)[genai.CACHE_CREATION_INPUT_TOKENS] == 300
    unknown = genai.usage_attributes(_UNKNOWN)
    assert unknown[genai.INPUT_TOKENS] == 500
    assert unknown[genai.CACHE_READ_INPUT_TOKENS] is None
    assert unknown[genai.CACHE_CREATION_INPUT_TOKENS] is None
