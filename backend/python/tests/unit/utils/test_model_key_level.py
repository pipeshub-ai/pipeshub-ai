"""A model provider refusing the key: ERROR the first time for the org within the hour, WARNING after."""

import json
import logging

import pytest

from app.agent_loop_lib.composition import APP_LOG_LINES
from app.core import org_context as oc
from app.utils import logging_fields
from app.utils.error_class import model_key_level
from harness_core.kernel.core.exceptions import TransportError


@pytest.fixture(autouse=True)
def _fresh_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logging_fields, "_log_once_last", {})


def _org(org_id: str) -> oc.OrgContext:
    return oc.OrgContext(org_id, "u1", "user", "jwt", "-")


def test_the_first_refusal_for_an_org_alerts_and_its_repeats_warn() -> None:
    with oc.bind(_org("o1")):
        assert [model_key_level("misconfigured") for _ in range(3)] == [logging.ERROR, logging.WARNING, logging.WARNING]
    with oc.bind(_org("o2")):
        assert model_key_level("misconfigured") == logging.ERROR  # another org's key is its own problem


def test_it_alerts_again_after_the_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([1000.0, 1000.0 + 3599, 1000.0 + 3601])
    monkeypatch.setattr(logging_fields.time, "monotonic", lambda: next(clock))
    with oc.bind(_org("o1")):
        assert [model_key_level("misconfigured") for _ in range(3)] == [logging.ERROR, logging.WARNING, logging.ERROR]


@pytest.mark.parametrize("cls", ["internal", "unavailable", "rate_limited", None])
def test_any_other_class_keeps_its_own_level(cls: str | None) -> None:
    assert model_key_level(cls) is None


def test_the_agents_failed_model_call_follows_it(caplog: pytest.LogCaptureFixture) -> None:
    log = logging.getLogger("test.model_key")
    caplog.set_level(logging.DEBUG, logger="test.model_key")
    with oc.bind(_org("o1")):
        for _ in range(2):
            refused = TransportError("401 Unauthorized", status_code=401)
            APP_LOG_LINES.log_failure(log, "llm_call.failed", refused, error_class="misconfigured", turn=0)
        APP_LOG_LINES.log_failure(log, "tool_call.end", TransportError("401", status_code=401), error_class="misconfigured")
    levels = [(r.getMessage(), r.levelno) for r in caplog.records]
    assert levels == [("llm_call.failed", logging.ERROR), ("llm_call.failed", logging.WARNING),
                      ("tool_call.end", logging.ERROR)]  # only the model call is gated


class _KeyRefused(Exception):
    log_error_class = "misconfigured"


def test_a_structured_call_the_provider_refused_follows_it_and_a_bad_reply_does_not() -> None:
    from app.utils.streaming import _model_call_level

    with oc.bind(_org("o1")):
        assert [_model_call_level(_KeyRefused()) for _ in range(2)] == [logging.ERROR, logging.WARNING]
    assert _model_call_level(json.JSONDecodeError("Expecting value", "{", 0)) is None  # the reply, not the key
