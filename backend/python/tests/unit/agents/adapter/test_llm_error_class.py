"""A model call that failed in the customer's model or account is classed by what the transport named, not as our bug.

Without an HTTP status (a filtered reply, a model that can't take tools, a stream that ended in the provider's error)
the call fell to ``internal``: an ERROR, a Slack alert, for something only the workspace's admin can change.
"""

from __future__ import annotations

import logging

import pytest
from pydantic import TypeAdapter, ValidationError

from app.utils.error_class import level_for
from harness_core.kernel.core.exceptions import TOOLS_UNSUPPORTED_CODE, TransportError
from harness_core.models.transports.base import llm_error_class
from harness_core.models.transports.content_filter import content_filter_error


@pytest.mark.parametrize(("error", "error_class"), [
    (content_filter_error("stream", "finish_reason=SAFETY"), "bad_request"),
    (TransportError("bind_tools() failed", code=TOOLS_UNSUPPORTED_CODE), "bad_request"),
    (TransportError("OpenAI API error (stream)", provider_code="context_length_exceeded"), "bad_request"),
    (TransportError("OpenAI API error (stream)", provider_code="insufficient_quota"), "rate_limited"),
    (TransportError("OpenAI API error (stream)", provider_code="model_not_found"), "not_found"),
])
def test_the_customers_model_failure_is_a_warning(error: TransportError, error_class: str) -> None:
    assert llm_error_class(error) == error_class
    assert level_for(error_class) == logging.WARNING


def test_a_refused_key_stays_misconfigured_whatever_its_code() -> None:
    assert llm_error_class(TransportError("refused", status_code=401, provider_code="model_not_found")) == "misconfigured"


def test_a_failure_nothing_names_is_still_ours() -> None:
    assert llm_error_class(TransportError("structured_output tool call not found in response")) == "internal"


def _bind_failure(cause: Exception) -> TransportError:
    error = TransportError("bind_tools() failed for 1 tool(s)", code=TOOLS_UNSUPPORTED_CODE)
    error.__cause__ = cause
    return error


def test_a_model_that_refuses_tools_is_the_customers() -> None:
    assert llm_error_class(_bind_failure(NotImplementedError("this model does not support tools"))) == "bad_request"


def _schema_validation_error() -> Exception:
    try:
        TypeAdapter(int).validate_python("not a number")
    except ValidationError as e:
        return e
    raise AssertionError("expected a ValidationError")


@pytest.mark.parametrize(
    "bug", [TypeError("unexpected keyword"), KeyError("function"), AttributeError("x"), _schema_validation_error()],
)
def test_a_binding_that_failed_in_our_code_stays_ours(bug: Exception) -> None:
    assert llm_error_class(_bind_failure(bug)) == "internal"
