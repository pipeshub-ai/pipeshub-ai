"""A model provider refusing the key: ERROR the first time for the org within the hour, WARNING after."""

import json
import logging

import httpx
import openai
import pytest

from app.agent_loop_lib.composition import APP_LOG_LINES
from app.core import org_context as oc
from app.services.base_client import ServiceAuthRefusedError
from app.utils import error_class, logging_fields
from app.utils.error_class import model_key_level
from harness_core.kernel.core.exceptions import TransportError
from tests.support.provider_errors import openai_error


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
    # The tool line carries the same refused key: gated too (log_failure applies the rule to every line of it).
    assert levels == [("llm_call.failed", logging.ERROR), ("llm_call.failed", logging.WARNING),
                      ("tool_call.end", logging.WARNING)]


class _KeyRefused(Exception):
    log_error_class = "misconfigured"


def test_a_structured_call_the_provider_refused_follows_it_and_a_bad_reply_does_not() -> None:
    from app.utils.streaming import _model_call_level

    with oc.bind(_org("o1")):
        assert [_model_call_level(_KeyRefused()) for _ in range(2)] == [logging.ERROR, logging.WARNING]
    assert _model_call_level(json.JSONDecodeError("Expecting value", "{", 0)) is None  # the reply, not the key


def _denied() -> openai.PermissionDeniedError:
    response = httpx.Response(403, request=httpx.Request("POST", "https://api.openai.test/v1/chat/completions"))
    return openai.PermissionDeniedError("Error code: 403", response=response, body=None)


@pytest.mark.parametrize("refused", [lambda: openai_error(401), _denied, lambda: TransportError("401", status_code=401)])
def test_any_failure_line_of_a_refused_model_key_follows_the_gate(caplog: pytest.LogCaptureFixture, refused) -> None:
    # A call site that passes no level (page OCR, parsing, search, image generation) gets the rule from log_failure.
    log = logging.getLogger("test.model_key.any")
    caplog.set_level(logging.DEBUG, logger=log.name)
    with oc.bind(_org("o1")):
        for event in ("page_ocr.all_pages_failed", "parse.failed"):
            error_class.log_failure(log, event, refused(), error_class="misconfigured")
    assert [r.levelno for r in caplog.records] == [logging.ERROR, logging.WARNING]


def test_a_refusal_of_our_own_service_auth_still_alerts_every_time(caplog: pytest.LogCaptureFixture) -> None:
    log = logging.getLogger("test.model_key.ours")
    caplog.set_level(logging.DEBUG, logger=log.name)
    for _ in range(2):
        error_class.log_failure(log, "connector.call_failed", ServiceAuthRefusedError("refused", status_code=401))
    assert [(r.error_class, r.levelno) for r in caplog.records] == [("misconfigured", logging.ERROR)] * 2
