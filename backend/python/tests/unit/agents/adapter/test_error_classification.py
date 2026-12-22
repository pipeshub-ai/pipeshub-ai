"""`classify_error` (`app/agents/agent_loop/error_classification.py`) — maps
raw agent/transport error strings to a stable `errorCode` + friendly
message, shared by `RespondPipeline` and `stream_bridge.py`."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agents.agent_loop.error_classification import classify_error, run_error_text


@pytest.mark.parametrize(
    ("raw", "expected_code"),
    [
        (
            "LLM call failed: LangChain transport error (complete): "
            "Error code: 429 - {'error': {'message': 'rate limit exceeded'}}",
            "rate_limit",
        ),
        ("Too many requests, please slow down", "rate_limit"),
        ("401 Unauthorized: invalid api key", "auth_error"),
        ("Error code: 403 - permission denied", "auth_error"),
        ("Error code: 503 - Service Unavailable", "server_error"),
        ("upstream returned 502 bad gateway", "server_error"),
        ("Request timed out after 30s", "timeout"),
        ("connection timeout while calling provider", "timeout"),
        ("something totally unexpected happened", "unknown"),
        (
            "Error code: 429 - {'error': {'message': 'You exceeded your current quota, "
            "please check your plan and billing details.', 'type': 'insufficient_quota'}}",
            "quota_exceeded",
        ),
        ("Your credit balance is too low to access the Anthropic API", "quota_exceeded"),
        ("APIConnectionError: Connection error.", "server_error"),
        # Azure OpenAI failures inside an open stream: no status code, only the wording.
        (
            "LLM call failed: OpenAI API error (stream): The system is currently "
            "experiencing high demand and cannot process your request. Please try again later.",
            "server_error",
        ),
        (
            "LLM call failed: OpenAI API error (stream): The server had an error processing "
            "your request. Sorry about that! You can retry your request.",
            "server_error",
        ),
        (
            "LLM call failed: OpenAI API error (stream): Your requests to gpt-5.4-mini for "
            "gpt-5.4-mini in eastus2 have exceeded token rate limit.",
            "rate_limit",
        ),
        (
            "LLM call failed: OpenAI API error (stream): Your input exceeds the context "
            "window of this model. Please adjust your input and try again.",
            "request_too_large",
        ),
        ("Anthropic API error: overloaded_error: Overloaded", "server_error"),
        (
            # Real Azure OpenAI prompt-shield rejection body (400 with
            # code=content_filter / ResponsibleAIPolicyViolation).
            "LangChain transport error (stream): Error code: 400 - {'error': "
            "{'message': \"The response was filtered due to the prompt triggering "
            "Azure OpenAI's content management policy. Please modify your prompt "
            "and retry.\", 'code': 'content_filter', 'status': 400, 'innererror': "
            "{'code': 'ResponsibleAIPolicyViolation', 'content_filter_result': "
            "{'jailbreak': {'detected': True, 'filtered': True}}}}}",
            "content_filter",
        ),
        ("openai content_policy_violation: request rejected", "content_filter"),
        (
            "LangChain transport error (stream): Error code: 400 - "
            "{'error': {'message': 'invalid Qwen3.8 reasoning_effort', "
            "'type': 'invalid_request_error'}}",
            "invalid_request",
        ),
        ("Error code: 400 - {'error': {'message': 'bad schema'}}", "invalid_request"),
        (
            "LangChain transport error (stream): Error code: 413 - "
            "{'error': {'message': 'Request too large for model'}}",
            "request_too_large",
        ),
        ("context length exceeded: 128000 max, got 150000", "request_too_large"),
        ("maximum context length is 4096 tokens", "request_too_large"),
        (
            "LangChain transport error (complete): Error code: 404 - {'error': "
            "{'code': 'DeploymentNotFound', 'message': 'The API deployment for this "
            "resource does not exist.'}}",
            "model_not_found",
        ),
        (
            "Error code: 404 - {'error': {'message': 'The model `gpt-9` does not exist', "
            "'code': 'model_not_found'}}",
            "model_not_found",
        ),
    ],
)
def test_classify_error_returns_expected_code(raw: str, expected_code: str) -> None:
    error_code, _ = classify_error(raw)
    assert error_code == expected_code


@pytest.mark.parametrize(
    ("raw", "expected_code"),
    [
        (
            "LLM call failed: LangChain transport error (complete): ValueError: Azure has not "
            "provided the response due to a content filter being triggered",
            "content_filter",
        ),
        (
            "LLM call failed: LangChain transport error (stream): ContentFilterFinishReasonError: "
            "Could not parse response content as the request was rejected by the content filter",
            "content_filter",
        ),
        ("Tool 'search' failed: no setting named content filter in this workspace", "unknown"),
    ],
)
def test_content_filter_wording_is_matched_only_in_sdk_phrases(raw: str, expected_code: str) -> None:
    assert classify_error(raw)[0] == expected_code


def test_content_filter_wins_over_status_code_hints() -> None:
    """An Azure content-filter body carries `'status': 400` and often other
    numeric fragments — it must still classify as content_filter (telling
    the user "try again" for a deterministic rejection is actively wrong)."""
    raw = "Error code: 400 - content management policy violation (429 mentioned in passing)"
    error_code, message = classify_error(raw)
    assert error_code == "content_filter"
    assert "rephrase" in message.lower() or "content filter" in message.lower()


def test_classify_error_user_message_never_leaks_raw_provider_text() -> None:
    """Regression guard for the original bug report — a raw 429 body must
    not be echoed back to the user verbatim."""
    raw = (
        "LLM call failed: LangChain transport error (complete): Error code: "
        "429 - {'error': {'message': 'Your requests to gpt-5.4 have exceeded rate limit.'}}"
    )
    _, message = classify_error(raw)
    assert "gpt-5.4" not in message
    assert "exceeded rate limit" not in message


def test_classify_error_is_case_insensitive() -> None:
    error_code, _ = classify_error("RATE LIMIT EXCEEDED")
    assert error_code == "rate_limit"


def test_classify_error_prioritizes_rate_limit_over_server_error_hints() -> None:
    """A 429 body that also happens to mention "503" in passing text should
    still classify as rate_limit — checked first since it's the most
    actionable code for the user (retry shortly vs. wait indefinitely)."""
    error_code, _ = classify_error("429 too many requests (peer also saw a 503 earlier)")
    assert error_code == "rate_limit"


def test_invalid_request_surfaces_provider_message() -> None:
    """A 400 invalid_request must show the provider's own message — retrying
    the same request cannot succeed, unlike rate-limit/5xx. Regression for
    Groq Qwen3.8 rejecting an unsupported reasoning_effort value while the
    UI only showed the generic 'unknown' apology."""
    raw = (
        "LangChain transport error (stream): Error code: 400 - "
        "{'error': {'message': 'invalid Qwen3.8 reasoning_effort', "
        "'type': 'invalid_request_error'}}"
    )
    error_code, message = classify_error(raw)
    assert error_code == "invalid_request"
    assert "invalid Qwen3.8 reasoning_effort" in message
    assert "LangChain transport error" not in message
    assert "invalid_request_error" not in message


def test_invalid_request_without_extractable_message_uses_canned_text() -> None:
    error_code, message = classify_error("Error code: 400 - malformed payload")
    assert error_code == "invalid_request"
    assert message == (
        "The AI model rejected this request. Ask a workspace admin to check the "
        "model settings in Workspace → AI Models."
    )


# -- request_too_large (413 / context-length) --


def test_request_too_large_wins_over_rate_limit_hints() -> None:
    """Groq returns 413 with `code: rate_limit_exceeded` and "rate limit" in
    the body.  That must classify as request_too_large — "try again in a
    moment" is wrong advice for a permanently oversized request."""
    raw = (
        "LangChain transport error (stream): Error code: 413 - "
        "{'error': {'message': 'Request too large for model `qwen/qwen3.8-27b` "
        "in organization `org_01jvkxz4twekr9rrb94kdf9qpk` service tier `on_demand` "
        "on input tokens per minute (ITPM): Limit 7000, Requested 13657, please "
        "reduce your message size and try again. Need more tokens? Upgrade to Dev "
        "Tier today at https://console.groq.com/settings/billing', "
        "'type': 'tokens', 'code': 'rate_limit_exceeded'}}"
    )
    error_code, message = classify_error(raw)
    assert error_code == "request_too_large"
    assert "Limit 7000" in message
    assert "rate limited" not in message.lower()


def test_request_too_large_surfaces_provider_message() -> None:
    raw = (
        "LangChain transport error (stream): Error code: 413 - "
        "{'error': {'message': 'Request too large for model `qwen/qwen3.8-27b`', "
        "'type': 'tokens'}}"
    )
    error_code, message = classify_error(raw)
    assert error_code == "request_too_large"
    assert "Request too large" in message
    assert "LangChain transport error" not in message


def test_request_too_large_context_length_exceeded() -> None:
    """OpenAI-style `context length exceeded` error."""
    raw = (
        "Error code: 400 - {'error': {'message': "
        "'This model\\'s maximum context length is 128000 tokens. "
        "However, your messages resulted in 150000 tokens.', "
        "'type': 'invalid_request_error', 'code': 'context_length_exceeded'}}"
    )
    error_code, message = classify_error(raw)
    assert error_code == "request_too_large"
    assert "128000" in message


def test_request_too_large_without_extractable_message_uses_canned_text() -> None:
    raw = "something about payload too large without structured body"
    error_code, message = classify_error(raw)
    assert error_code == "request_too_large"
    assert message == (
        "This conversation is too long for the selected model. Shorten your "
        "message or start a new conversation."
    )


def test_context_that_cannot_fit_the_window_is_request_too_large() -> None:
    """The agent stops before the model call when the shapers cannot fit the
    context; the user is told the conversation is too long, not that
    something went wrong."""
    error_code, message = classify_error(
        "Context could not be shaped: Context (250000 tokens) exceeds budget "
        "(200000 tokens) after all compaction attempts"
    )
    assert error_code == "request_too_large"
    assert message.startswith("This conversation is too long for the selected model")


def test_provider_account_metadata_is_redacted_from_surfaced_messages() -> None:
    """Provider messages carry the provider account's own identifiers and
    account links; the user sees the explanation, not the tenant metadata."""
    raw = (
        "LangChain transport error (complete): Error code: 400 - {'error': {'message': "
        "'The model gpt-4o does not exist or organization org-AbC123xyz does not have "
        "access to it. See https://platform.openai.com/docs/models for details.', "
        "'type': 'invalid_request_error'}}"
    )
    code, user_message = classify_error(raw)
    assert code == "invalid_request"
    assert "org-AbC123xyz" not in user_message
    assert "platform.openai.com" not in user_message
    assert "https://" not in user_message
    assert "The model gpt-4o does not exist" in user_message


def test_rate_limit_with_a_billing_link_is_still_a_rate_limit() -> None:
    """Groq's per-minute limits link to its billing page; that is not an empty balance."""
    raw = (
        "Error code: 429 - {'error': {'message': 'Rate limit reached for model `llama` on "
        "tokens per minute. Upgrade to Dev Tier today at https://console.groq.com/settings/billing'}}"
    )
    assert classify_error(raw)[0] == "rate_limit"


@pytest.mark.parametrize(
    "raw",
    [
        "Error code: 429 - rate limit exceeded",
        "401 Unauthorized: invalid api key",
        "Error code: 503 - Service Unavailable",
        "Request timed out after 30s",
        "something totally unexpected happened",
        "Error code: 429 - {'error': {'type': 'insufficient_quota'}}",
        "Error code: 404 - {'error': {'code': 'model_not_found'}}",
    ],
)
def test_user_messages_speak_plainly_and_say_what_to_do(raw: str) -> None:
    _, message = classify_error(raw)
    assert "AI service" not in message
    assert "Error code" not in message
    assert any(step in message for step in ("try again", "Try again", "admin", "Wait"))


def test_classify_exception_keeps_a_missing_model_message() -> None:
    from app.agents.agent_loop.error_classification import classify_exception
    from app.utils.llm import LLMNotConfiguredError

    exc = LLMNotConfiguredError()
    assert classify_exception(exc) == ("llm_not_configured", str(exc))


def test_classify_exception_keeps_a_private_mode_placement_refusal_code() -> None:
    """A Private AI mode's refusal of a model that is not local keeps its own code on the RUN_ERROR, so an API or MCP
    client can tell it from a missing model; any other placement refusal without an answer code still reads as one."""
    from app.agents.agent_loop.error_classification import classify_exception
    from app.ai_mode.funnel import NOT_LOCAL_REASON, ModelNotLocalError
    from app.utils.llm import ModelNotAllowedError

    refused = ModelNotLocalError.because(NOT_LOCAL_REASON.format(what="AI model"), "AI model")
    assert classify_exception(refused) == ("AI_MODE_PLACEMENT_REFUSED", str(refused))
    assert classify_exception(ModelNotAllowedError("not here"))[0] == "llm_not_configured"


def test_classify_exception_classifies_other_exceptions_by_text() -> None:
    from app.agents.agent_loop.error_classification import classify_exception

    assert classify_exception(RuntimeError("Error code: 429 - rate limit"))[0] == "rate_limit"


class TestErrorDetail:
    """`error_detail`: the provider's own reason for a failure someone has to fix, which the web app shows beside its
    words for the answer's code; nothing for a failure that waiting fixes, nor for a rejected key."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (
                "LLM call failed: Error code: 429 - {'error': {'message': 'You exceeded your current quota, please "
                "check your plan and billing details.', 'type': 'insufficient_quota'}}",
                "You exceeded your current quota, please check your plan and billing details.",
            ),
            (
                "Error code: 404 - {'error': {'message': 'The model `gpt-9` does not exist', 'code': 'model_not_found'}}",
                "The model `gpt-9` does not exist",
            ),
            (
                # A gateway's per-user budget: its own code, and the reason says which limit.
                "LLM call failed: Error code: 400 - {'error': {'message': 'Budget has been exceeded! Current cost: "
                "12.5, Max budget: 10.0', 'type': 'budget_exceeded', 'code': '400'}}",
                "Budget has been exceeded! Current cost: 12.5, Max budget: 10.0",
            ),
            (
                # Google's genai SDK words its errors `<status> <STATUS>. {...}`.
                "LLM call failed: Gemini transport error (complete): 400 INVALID_ARGUMENT. {'error': {'code': 400, "
                "'message': 'Model gemini-9 is not found for API version v1beta.', 'status': 'INVALID_ARGUMENT'}}",
                "Model gemini-9 is not found for API version v1beta.",
            ),
        ],
    )
    def test_a_failure_to_fix_gives_the_providers_reason(self, raw: str, expected: str) -> None:
        from app.agents.agent_loop.error_classification import error_detail

        assert error_detail(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "Error code: 429 - {'error': {'message': 'Your requests to gpt-5.4 have exceeded rate limit.'}}",
            "Error code: 503 - {'error': {'message': 'The engine is currently overloaded on host 10.0.0.4'}}",
            "Request timed out after 30s",
            "tool exploded",
            "",
            None,
        ],
    )
    def test_a_passing_failure_or_one_without_a_body_gives_none(self, raw: str | None) -> None:
        from app.agents.agent_loop.error_classification import error_detail

        assert error_detail(raw) is None

    @pytest.mark.parametrize(
        "key",
        [
            "abc123def456ghi789",  # short
            "abc.def.ghi.jkl",  # dotted
            "abcdefghijklmnopqrstuvwx",  # letters only
            "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789",  # a known shape
        ],
    )
    def test_a_rejected_key_gives_none_whatever_its_answer_quotes(self, key: str) -> None:
        """A provider can quote the key back in any shape, and only its value could be masked for sure: a rejected
        key's answer keeps its code's words alone (the AI model check shows the provider's reason, masked by value)."""
        from app.agents.agent_loop.error_classification import error_detail

        for raw in (
            f"Error code: 401 - {{'error': {{'message': 'Incorrect API key provided: {key}.', 'code': 'invalid_api_key'}}}}",
            "LLM call failed: Anthropic API error (complete): Error code: 401 - {'type': 'error', 'error': "
            f"{{'type': 'authentication_error', 'message': 'invalid x-api-key {key}'}}}}",
            f"Error code: 403 - {{'error': {{'message': 'Permission denied for key {key}'}}}}",
            "401 Unauthorized: invalid api key",
        ):
            assert classify_error(raw)[0] == "auth_error", raw
            assert error_detail(raw) is None, raw

    @pytest.mark.parametrize(
        "raw",
        [
            # A key named like a quota hint: the answer reads as quota_exceeded, but the failure is the key's.
            "Error code: 401 - {'error': {'message': 'Incorrect API key provided: credit_balance.', "
            "'code': 'invalid_api_key'}}",
            "Error code: 429 - {'error': {'message': 'insufficient_quota for api_key abc.def', 'type': 'insufficient_quota'}}",
            "Error code: 404 - {'error': {'message': 'No deployment for this API key: abc123', 'code': 'DeploymentNotFound'}}",
        ],
    )
    def test_a_keys_failure_in_another_class_gives_none(self, raw: str) -> None:
        from app.agents.agent_loop.error_classification import error_detail

        assert classify_error(raw)[0] != "auth_error"
        assert error_detail(raw) is None

    def test_keys_links_and_account_ids_are_removed(self) -> None:
        from app.agents.agent_loop.error_classification import error_detail

        detail = error_detail(
            "Error code: 404 - {'error': {'message': 'The model gpt-9 does not exist or the request with "
            "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789 for organization org-AbC123xyz has no access to it. See "
            "https://platform.openai.com/docs/models.', 'code': 'model_not_found'}}"
        )
        assert detail is not None and detail.startswith("The model gpt-9 does not exist")
        assert "abcdefghijklmnopqrstuvwxyz0123456789" not in detail
        assert "org-AbC123xyz" not in detail
        assert "https://" not in detail

    @pytest.mark.parametrize(
        "key",
        [
            "0123456789abcdef0123456789abcdef",  # Azure-style hex
            "AbCdEf0123456789GhIjKl",  # 22 letters and digits
            "live_0123456789abcdefghij-klmnopqrstuv",  # separators, 38 long
        ],
    )
    def test_a_bare_key_the_provider_quotes_is_removed(self, key: str) -> None:
        from app.agents.agent_loop.error_classification import error_detail

        detail = error_detail(f"Error code: 400 - {{'error': {{'message': 'Unrecognized request argument: {key}.'}}}}")
        assert detail == "Unrecognized request argument: [redacted]."

    def test_a_bare_key_across_the_length_cap_leaves_no_fragment(self) -> None:
        """The key is masked in the whole message, before the cap: cut first, its first half would match nothing."""
        from app.agents.agent_loop.error_classification import error_detail

        key = "0123456789abcdef0123456789abcdef"
        lead = "word " * 44 + "abc "  # 224 characters of short words: the key starts across the cut
        detail = error_detail(f"Error code: 400 - {{'error': {{'message': '{lead}{key} and more'}}}}")
        assert detail is not None and len(detail) <= 240
        assert "0123456789abcdef" not in detail
        assert detail.startswith(lead + "[redacted]")

    @pytest.mark.parametrize(
        "model", ["claude-3-5-sonnet-20241022", "gpt-4o-2024-08-06", "gemini-2.5-flash-preview-05-20"]
    )
    def test_a_model_name_is_kept(self, model: str) -> None:
        from app.agents.agent_loop.error_classification import error_detail

        raw = f"Error code: 404 - {{'error': {{'message': 'The model `{model}` does not exist', 'code': 'model_not_found'}}}}"
        assert error_detail(raw) == f"The model `{model}` does not exist"

    def test_googles_form_leaves_the_answer_as_it_was(self) -> None:
        """Only `error_detail` reads Google's `400 INVALID_ARGUMENT. {...}` body: `classify_error`'s answer for it
        is the one it gave before, with its advice whole."""
        raw = "400 INVALID_ARGUMENT. {'error': {'code': 400, 'message': 'request too large'}}"
        assert classify_error(raw) == ("request_too_large", classify_error("request too large")[1])
        from app.agents.agent_loop.error_classification import error_detail

        assert error_detail(raw) == "request too large"

    def test_a_long_reason_is_capped(self) -> None:
        from app.agents.agent_loop.error_classification import error_detail

        detail = error_detail("Error code: 400 - {'error': {'message': '" + "bad value " * 100 + "'}}")
        assert detail is not None and len(detail) <= 240 and detail.endswith("…")


class TestRunErrorText:
    """What the user's answer is classified from: the raw text an `AgentResult` keeps, else `error` (a duck-typed
    result, like the stubs the chat-stream e2e tests and older callers pass, keeps none)."""

    def test_an_agent_result_gives_its_raw_text(self) -> None:
        from app.agent_loop_lib.core.types import AgentResult, Goal

        result = AgentResult(goal=Goal(description="q"), success=False, error="LLM call failed: rate_limited (X, HTTP 429)")
        assert run_error_text(result.with_error_detail("LLM call failed: Error code: 429")) == "LLM call failed: Error code: 429"
        assert run_error_text(result.with_error_detail(None)) == "LLM call failed: rate_limited (X, HTTP 429)"

    @pytest.mark.parametrize(("result", "expected"), [
        (SimpleNamespace(success=True, error=None), None),
        (SimpleNamespace(success=False, error="tool exploded"), "tool exploded"),
        (SimpleNamespace(success=True), None),
    ])
    def test_a_result_without_raw_text_gives_its_error(self, result: object, expected: str | None) -> None:
        assert run_error_text(result) == expected
