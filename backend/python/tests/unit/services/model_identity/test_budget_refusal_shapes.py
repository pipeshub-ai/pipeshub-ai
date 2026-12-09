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
    is_budget_refusal,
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


def test_an_error_that_only_quotes_a_budget_body_is_not_a_refusal() -> None:
    """Only a provider's own error object is read: a wrapper of ours that kept the text, or a parser quoting a document, is not."""
    wrapped = VectorStoreError(
        "Failed to store documents in vector store",
        details={"error": "402 None. {'type': 'budget_exceeded', 'message': 'budget exceeded: 1 >= 1'}"},
    )
    assert not is_budget_refusal(wrapped)
    assert not is_budget_refusal(ValueError("row {'type': 'budget_exceeded', 'message': 'from the CSV'}"))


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


NESTED = {"error": {"type": "budget_exceeded", "message": "Budget has been exceeded! Current cost: 5.1, Max budget: 5.0", "code": "400"}}


def _nested_shapes() -> dict[str, BaseException]:
    import litellm

    response = httpx.Response(400, json=NESTED, request=httpx.Request("POST", "http://gateway/v1/chat/completions"))
    http = httpx.Response(400, json=NESTED, request=httpx.Request("POST", "http://gateway/v1beta/models"))
    try:
        genai_errors.APIError.raise_for_response(http)
    except genai_errors.APIError as gemini:
        gemini_error: BaseException = gemini
    return {
        "openai": openai.BadRequestError(f"Error code: 400 - {NESTED}", response=response, body=NESTED["error"]),
        "gemini": gemini_error,
        "litellm": litellm.APIError(400, str(NESTED), "gemini", "gemini-flash"),
    }


@pytest.mark.parametrize("name", ["openai", "gemini", "litellm"])
def test_a_budget_body_at_http_400_is_a_budget_whatever_the_status(name: str) -> None:
    """LiteLLM's proxy nests the body and answers 400: the indexing reason must not blame the file."""
    exc = _nested_shapes()[name]
    wrapped = VectorStoreError("Failed to store documents in vector store", details={"error": str(exc)})
    wrapped.__cause__ = exc
    assert "usage limit" in user_errors.to_user_reason(wrapped)
    assert user_errors.provider_error_code(exc) == BUDGET_EXCEEDED_CODE


def test_a_budget_body_in_a_stream_error_event_without_a_status_is_a_budget_refusal() -> None:
    exc = openai.APIError("Budget has been exceeded!", request=httpx.Request("POST", "http://gateway/v1"), body=NESTED["error"])
    hit = policy_error_from_exception(exc)
    assert hit is not None and hit.kind is GatewayPolicyKind.BUDGET
    assert classify_exception(exc)[0] == BUDGET_EXCEEDED_CODE


def test_a_huge_braced_error_text_is_not_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Counted, not timed: a wall-clock bound flakes on a loaded runner. No parse call may be made for it."""
    from app.services.model_identity import errors

    parses: list[int] = []
    real = errors._parse_body
    monkeypatch.setattr(errors, "_parse_body", lambda body: (parses.append(len(str(body))), real(body))[1])
    huge = RuntimeError("upstream answered 500: " + str({"rows": [{"id": i, "text": "x" * 50} for i in range(60_000)]}))
    assert not is_budget_refusal(huge)
    MessageErrorClassifier.classify_by_exception(huge)
    error_class.classify_error(huge)
    assert parses == []


def test_a_text_without_a_policy_marker_is_never_parsed() -> None:
    assert classify_gateway_text("402 None. {'message': 'nothing about money here'}") is None
    assert classify_gateway_text("{" * 100_000) is None


def test_a_bare_429_text_with_braces_is_left_to_the_callers_that_know_the_status() -> None:
    """Text with no OpenAI prefix and a marker word, but no budget or access refusal in it: not a policy hit."""
    assert classify_gateway_text('429 None. {"message": "slow down; see the budget guide"}') is None


@pytest.mark.parametrize("shape", ["openai", "gemini", "litellm"])
def test_a_provider_out_of_credit_is_terminal_in_every_sdk_shape(shape: str) -> None:
    import litellm

    quota = {"error": {"message": "You exceeded your current quota", "type": "insufficient_quota", "code": "insufficient_quota"}}
    request = httpx.Request("POST", "http://x/v1")
    if shape == "openai":
        exc: BaseException = openai.RateLimitError(
            "Error code: 429", response=httpx.Response(429, json=quota, request=request), body=quota["error"]
        )
    elif shape == "gemini":
        try:
            genai_errors.APIError.raise_for_response(httpx.Response(429, json=quota, request=request))
        except genai_errors.APIError as err:
            exc = err
    else:
        exc = litellm.APIError(429, str(quota), "gemini", "gemini-flash")
    assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TERMINAL


def test_the_prefix_cap_alone_keeps_a_word_bearing_megabyte_from_being_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A text that carries the policy word is parsed, but only its first 8 KB: the body at the end is never reached."""
    from app.services.model_identity import errors

    seen: list[int] = []
    real = errors.classify_gateway_error
    monkeypatch.setattr(errors, "classify_gateway_error", lambda status, body, *a, **k: (seen.append(len(body)), real(status, body, *a, **k))[1])
    text = "budget " + "x" * 8_000_000 + " {'type': 'budget_exceeded'}"
    assert classify_gateway_text(text) is None
    assert all(length <= 8192 for length in seen)


def test_the_policy_word_gate_alone_keeps_a_wordless_megabyte_from_being_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.model_identity import errors

    calls: list[object] = []
    monkeypatch.setattr(errors, "classify_gateway_error", lambda *a, **k: calls.append(a))
    assert classify_gateway_text("{'rows': [" + "{'id': 1}, " * 700 + "]}") is None  # inside the cap, no policy word
    assert calls == []


def test_a_record_failed_at_the_budget_wall_stays_failed_and_is_not_retried() -> None:
    """The wall error wraps the refusal it ended on; it must not read as the transient refusal again."""
    from app.exceptions.indexing_exceptions import ProviderRateLimitedTooLongError

    wall = ProviderRateLimitedTooLongError("The model budget stayed spent for over 24 hours", doc_id="r")
    wall.__cause__ = _openai_402()
    assert MessageErrorClassifier.classify_by_exception(wall) == MessageErrorType.TERMINAL


def test_a_provider_permission_error_that_carries_a_budget_body_logs_as_rate_limited() -> None:
    body = {"error": {"type": "budget_exceeded", "message": "Budget has been exceeded!"}}
    response = httpx.Response(403, json=body, request=httpx.Request("POST", "http://gateway/v1/chat/completions"))
    refused = openai.PermissionDeniedError("Error code: 403", response=response, body=body["error"])
    assert error_class.classify_error(refused) == "rate_limited"
    plain = openai.PermissionDeniedError(
        "Error code: 403", response=httpx.Response(403, request=response.request), body={"message": "bad key"}
    )
    assert error_class.classify_error(plain) == "misconfigured"


def test_a_bug_raised_while_a_budget_refusal_propagates_is_still_internal() -> None:
    try:
        try:
            raise _openai_402()
        except openai.APIStatusError:
            raise TypeError("our bug") from None
    except TypeError as bug:
        assert error_class.classify_error(bug) == "internal"
    try:
        try:
            raise _openai_402()
        except openai.APIStatusError as refusal:
            raise TypeError("our bug") from refusal
    except TypeError as bug:
        assert error_class.classify_error(bug) == "internal"


def _bug_raised_while_handling(refusal: BaseException) -> BaseException:
    try:
        try:
            raise refusal
        except Exception:
            {}["missing"]  # a bug in the handler: the refusal is only its __context__
    except KeyError as bug:
        return bug
    raise AssertionError


def test_a_bug_raised_while_handling_a_refusal_is_not_a_refusal() -> None:
    """Only an explicit cause (``raise ... from``) says the failure was the refusal; an implicit context may be unrelated."""
    bug = _bug_raised_while_handling(_openai_402())
    assert not is_budget_refusal(bug)
    assert error_class.classify_error(bug) == "internal"


def test_the_store_failure_that_wraps_a_refusal_with_from_is_still_one() -> None:
    """The incident's shape: both VectorStoreError raise sites use ``from e``."""
    for make in (_openai_402, lambda: genai_errors.ClientError(402, BODY, None)):
        refusal = make()
        try:
            try:
                raise refusal
            except Exception as e:
                raise VectorStoreError("Failed to store documents in vector store") from e
        except VectorStoreError as outer:
            assert is_budget_refusal(outer)
            assert MessageErrorClassifier.classify_by_exception(outer) == MessageErrorType.TRANSIENT


def test_an_application_error_that_quotes_a_budget_body_is_not_a_policy_refusal_for_chat() -> None:
    quoting = ValueError("could not parse row {'type': 'budget_exceeded', 'message': 'from the CSV'}")
    assert policy_error_from_exception(quoting) is None
    assert classify_exception(quoting)[0] != BUDGET_EXCEEDED_CODE
    assert classify_model_exception(quoting) != BUDGET_EXCEEDED_CODE


def test_langchain_own_errors_quote_model_output_and_are_not_a_refusal() -> None:
    from langchain_core.exceptions import OutputParserException

    quoting = OutputParserException("bad output {'type': 'budget_exceeded', 'message': 'budget exceeded: 1 >= 1'}")
    assert not is_budget_refusal(quoting)
    assert error_class.classify_error(quoting) != "rate_limited"
    # a genuine provider refusal under a LangChain wrapper is still read through its cause
    wrapper = OutputParserException("call failed")
    wrapper.__cause__ = _openai_402()
    assert is_budget_refusal(wrapper)


def test_a_bug_raised_while_handling_the_extraction_services_budget_answer_is_not_a_refusal() -> None:
    """The marker the service's answer carries is read through explicit causes only, like a provider's body."""
    from app.services.extraction.client import ExtractionBudgetRefusedError

    bug = None
    try:
        try:
            raise ExtractionBudgetRefusedError(message="Document classification call failed: the budget is spent")
        except Exception:
            {}["missing"]  # a bug in the handler: the refusal is only its __context__
    except KeyError as caught:
        bug = caught
    assert bug is not None and not is_budget_refusal(bug)

    try:
        try:
            raise ExtractionBudgetRefusedError(message="x")
        except Exception as refusal:
            raise RuntimeError("wrapped") from refusal
    except RuntimeError as wrapped:
        assert is_budget_refusal(wrapped)


@pytest.mark.parametrize(("status", "is_refusal"), [(402, True), (422, True), (400, False)])
def test_a_flattened_error_text_is_read_by_the_status_it_names(status: int, is_refusal: bool) -> None:
    """The SDK flattens a refused response to ``Error code: <status> - {...}``. The gateway's in-call budget refusal arrives as 402 or
    422 with the generic ``invalid_request_error`` type; a provider's own 400 with the same words is an invalid request."""
    text = (
        f"Error code: {status} - {{'error': {{'message': 'Budget has been exceeded! Current cost: 2.0, Max budget: 1.0', "
        "'type': 'invalid_request_error', 'param': None, 'code': None}}"
    )
    assert (classify_gateway_text(text) is not None) is is_refusal
