"""A model gateway's budget refusal reaches PipesHub in several shapes, and every one is a budget refusal.

The gateway answers HTTP 402 with the policy body at the top level (``{'type': 'budget_exceeded', 'message': ...}``).
The OpenAI SDK keeps that body on the exception. The Gemini SDK and LiteLLM flatten it into their message
(``402 None. {...}``, ``litellm.APIError: {...}``) with no ``Error code:`` prefix. Each must classify the same way, in
chat, in the indexing reason shown next to a file and in the failure log.
"""

from __future__ import annotations

import httpx
import openai
import pytest
from google.genai import errors as genai_errors

from app.agents.agent_loop.error_classification import (
    classify_error,
    classify_exception,
    classify_model_exception,
)
from app.exceptions.indexing_exceptions import VectorStoreError
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.services.model_identity.errors import (
    BUDGET_EXCEEDED_CODE,
    GatewayPolicyKind,
    classify_gateway_text,
    policy_error_from_exception,
)
from app.utils import error_class, user_errors

BODY = {
    "type": "budget_exceeded",
    "message": "model_config * on gemini budget exceeded: 100.0048 >= 100.0000 dollars",
}


def _openai_402() -> BaseException:
    response = httpx.Response(402, json=BODY, request=httpx.Request("POST", "http://gateway/v1/chat/completions"))
    return openai.APIStatusError(f"Error code: 402 - {BODY}", response=response, body=BODY)


def _gemini_402() -> BaseException:
    return genai_errors.ClientError(402, BODY, None)


def _litellm_402() -> BaseException:
    import litellm

    return litellm.APIError(402, str(BODY), "gemini", "gemini-flash")


SHAPES = {"openai": _openai_402, "gemini": _gemini_402, "litellm": _litellm_402}


@pytest.fixture(params=sorted(SHAPES))
def refusal(request: pytest.FixtureRequest) -> BaseException:
    return SHAPES[request.param]()


@pytest.mark.parametrize(
    "text",
    [
        "402 None. {'type': 'budget_exceeded', 'message': 'on gemini budget exceeded: 100.0048 >= 100.0000 dollars'}",
        "litellm.APIError: {'type': 'budget_exceeded', 'message': 'x'}",
        "LLM call failed: LangChain transport error (complete): 402 None. {'type': 'budget_exceeded'}",
    ],
)
def test_a_flattened_budget_body_without_the_sdk_prefix_is_a_budget_refusal(text: str) -> None:
    hit = classify_gateway_text(text)
    assert hit is not None
    assert hit.kind is GatewayPolicyKind.BUDGET


def test_the_exception_is_a_budget_refusal_in_every_sdk_shape(refusal: BaseException) -> None:
    hit = policy_error_from_exception(refusal)
    assert hit is not None
    assert hit.kind is GatewayPolicyKind.BUDGET


def test_chat_reports_the_budget_code_and_a_usage_limit_message(refusal: BaseException) -> None:
    code, message = classify_exception(refusal)
    assert code == BUDGET_EXCEEDED_CODE
    assert "usage limit" in message
    assert classify_model_exception(refusal) == BUDGET_EXCEEDED_CODE


def test_chat_reports_the_budget_code_for_the_flattened_text(refusal: BaseException) -> None:
    code, message = classify_error(f"LLM call failed: LangChain transport error (complete): {refusal}")
    assert code == BUDGET_EXCEEDED_CODE
    assert "usage limit" in message


def test_the_failure_log_class_is_not_a_bad_request_or_an_upstream_fault(refusal: BaseException) -> None:
    assert error_class.classify_error(refusal) == "rate_limited"


def test_a_bare_402_status_keeps_its_class() -> None:
    """Only a body that says budget changes the class: a 402 from anything else is still a refused request."""
    assert error_class.classify_error(402) == "bad_request"


def test_the_indexing_reason_names_the_usage_limit_not_the_file(refusal: BaseException) -> None:
    wrapped = VectorStoreError("Failed to store documents in vector store", details={"error": str(refusal)})
    wrapped.__cause__ = refusal
    reason = user_errors.to_user_reason(wrapped)
    assert "usage limit" in reason
    assert "contents" not in reason


def test_an_indexing_job_refused_for_budget_is_retried_never_dead_lettered(refusal: BaseException) -> None:
    wrapped = VectorStoreError("Failed to store documents in vector store", details={"error": str(refusal)})
    wrapped.__cause__ = refusal
    assert MessageErrorClassifier.classify_by_exception(refusal) == MessageErrorType.TRANSIENT
    assert MessageErrorClassifier.classify_by_exception(wrapped) == MessageErrorType.TRANSIENT


def test_a_job_whose_text_only_carries_the_budget_body_is_still_retried() -> None:
    wrapped = VectorStoreError(
        "Failed to store documents in vector store",
        details={"error": "402 None. {'type': 'budget_exceeded', 'message': 'budget exceeded'}"},
    )
    assert MessageErrorClassifier.classify_by_exception(wrapped) == MessageErrorType.TRANSIENT


def test_a_provider_that_is_out_of_credit_is_still_terminal() -> None:
    """Unchanged: no wait refills a provider account, so the job fails with that reason."""
    body = {"error": {"message": "no credit", "type": "insufficient_quota", "code": "insufficient_quota"}}
    response = httpx.Response(429, json=body, request=httpx.Request("POST", "http://x/v1/embeddings"))
    exc = openai.RateLimitError("no credit", response=response, body=body["error"])
    assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TERMINAL


def test_an_ordinary_402_without_a_budget_body_is_unchanged() -> None:
    exc = Exception("payment required")
    exc.status_code = 402  # type: ignore[attr-defined]
    assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TERMINAL
