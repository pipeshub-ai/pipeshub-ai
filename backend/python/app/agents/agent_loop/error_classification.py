"""Classifies raw agent/transport error strings into a stable `errorCode`
plus a user-friendly message, so the frontend can render something better
than a raw exception string (e.g. `LLM call failed: LangChain transport
error (complete): Error code: 429 - {...}`) and — for `rate_limit`/
`server_error`/`timeout` — offer a "try again" affordance instead of a dead
end.

`invalid_request` (provider 400) and `request_too_large` (413 / context-
length exceeded) are exceptions to the "never leak provider text" rule:
retrying the same request cannot succeed, so the provider's own
`error.message` is the only useful thing to show (e.g. Groq's
`invalid Qwen3.8 reasoning_effort` or its token-limit detail).
Rate-limit / auth / 5xx bodies still stay canned.

Shared by `RespondPipeline._emit_error_response` (agent run completed with
`success=False`) and `stream_bridge.py`'s top-level exception handler
(anything that blew up before/around the agent run itself), so both error
surfaces produce the same `errorCode` vocabulary for a given underlying
failure.

Deliberately string-matching rather than inspecting exception types: by the
time an error reaches these call sites it has already been flattened to
`AgentResult.error` (a `str`) by `Agent.fail()`, so the original exception
object/type is no longer available.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from http import HTTPStatus
from typing import TYPE_CHECKING

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.model_identity.errors import (
    BUDGET_EXCEEDED_CODE,
    MODEL_ACCESS_DENIED_CODE,
    GatewayPolicyKind,
    classify_for_user,
    policy_error_from_exception,
)
from app.utils.cloud_identity import CloudIdentityError, CloudIdentityUnavailableError
from app.utils.log_redaction import URL_PATTERN, redact_secrets_in_text

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

# Provider content-moderation rejections (Azure `content_filter` /
# `ResponsibleAIPolicyViolation`, OpenAI `content_policy_violation`, ...).
# Checked FIRST: these bodies routinely also contain words that match the
# broader hint lists below, and unlike every other class this one is
# deterministic — retrying the identical prompt always fails again, so
# telling the user "please try again" (the rate-limit/server-error advice)
# would be actively wrong.
_CONTENT_FILTER_HINTS = (
    "content_filter",
    # The SDKs' wording for a filtered finish (langchain-openai's Azure model,
    # openai's ContentFilterFinishReasonError); anchored, so a bare mention of
    # "content filter" elsewhere in an error is not a refusal.
    "due to a content filter",
    "rejected by the content filter",
    "content management policy",
    "content policy",
    "content_policy",
    "responsibleaipolicyviolation",
    "content filtering polic",
)
# Checked BEFORE rate_limit: Groq (and others) return 413 with
# `code: rate_limit_exceeded` and "rate limit" in the body, but the request
# is permanently too large — "try again in a moment" is wrong advice.
_REQUEST_TOO_LARGE_HINTS = (
    "request too large",
    "payload too large",
    "error code: 413",
    "reduce your message size",
    "context length exceeded",
    "context_length_exceeded",
    "maximum context length",
    # Azure OpenAI: "Your input exceeds the context window of this model."
    "exceeds the context window",
    # `Agent.step` ends the run with this when the shapers cannot fit the
    # context into the model's window (see agent_loop_lib/context/errors.py).
    "context could not be shaped",
)
# Checked BEFORE rate_limit: OpenAI reports a used-up balance as a 429 too, but
# waiting a minute never fixes it.
_QUOTA_HINTS = (
    "insufficient_quota",
    "credit_balance",
    "exceeded your current quota",
    "credit balance is too low",
)
_RATE_LIMIT_HINTS = ("429", "rate limit", "rate_limit", "too many requests")
_AUTH_HINTS = ("401", "403", "unauthorized", "authentication", "invalid api key", "permission denied")
# OpenAI `model_not_found`, Azure `DeploymentNotFound`: the configured model name is wrong.
_MODEL_NOT_FOUND_HINTS = ("error code: 404", "model_not_found", "deploymentnotfound")
# Matched after content_filter: Azure prompt-shields are also HTTP 400.
_INVALID_REQUEST_HINTS = ("invalid_request_error", "error code: 400")
_SERVER_ERROR_HINTS = (
    "500",
    "502",
    "503",
    "504",
    "service unavailable",
    "bad gateway",
    "connection error",
    "connection refused",
    "apiconnectionerror",
    # A failure inside an open stream arrives without its HTTP status, only the
    # provider's wording (Azure OpenAI 503 / 500, Anthropic overloaded_error).
    "high demand",
    "server had an error",
    "server_error",
    "service_unavailable",
    "overloaded",
)
_TIMEOUT_HINTS = ("timeout", "timed out")
_RECONCILIATION_HINT = "needs_reconciliation:"

_USER_MESSAGES: dict[str, str] = {
    "content_filter": (
        "The AI provider's content filter blocked this request. This is often a "
        "false positive triggered by something in the conversation or in retrieved "
        "documents rather than by your question itself. Please rephrase your "
        "question, or start a new conversation and try again."
    ),
    "quota_exceeded": (
        "The AI model's account has run out of credit or reached its usage limit. "
        "Ask a workspace admin to top it up, or to pick another model in "
        "Workspace → AI Models."
    ),
    "rate_limit": (
        "The AI model's provider is limiting requests right now. "
        "Wait a minute, then try again."
    ),
    "auth_error": (
        "The AI model's provider rejected its API key. Ask a workspace admin to "
        "check the key in Workspace → AI Models."
    ),
    "model_not_found": (
        "The AI model's provider couldn't find this model at its endpoint. Ask a "
        "workspace admin to check the model name and endpoint in Workspace → AI Models."
    ),
    "request_too_large": (
        "This conversation is too long for the selected model. Shorten your "
        "message or start a new conversation."
    ),
    "invalid_request": (
        "The AI model rejected this request. Ask a workspace admin to check the "
        "model settings in Workspace → AI Models."
    ),
    "server_error": (
        "The AI model's provider isn't responding right now. "
        "Please try again in a minute."
    ),
    "timeout": "The AI model took too long to answer. Please try again.",
    "unknown": (
        "Something went wrong while answering. Please try again, and if it keeps "
        "happening, contact your workspace admin."
    ),
    "needs_reconciliation": (
        "A tool action may have completed before its result was recorded. "
        "An administrator must reconcile the action before this run can continue."
    ),
    # A model call that ran out of time or could not reach the model's server (`model_failure_answer`). The `_cpu`
    # forms are for the Private CPU mode, which is sized for trying PipesHub out: they point at a GPU deployment.
    "model_timeout": (
        "The AI model took too long to start answering. Try again, or ask a shorter question."
    ),
    "model_timeout_cpu": (
        "The local AI model took too long to start answering. Try again or ask a shorter question. If this keeps "
        "happening, ask your admin about a GPU deployment."
    ),
    "answer_cut_off": (
        "The AI model stopped responding partway through, so this answer is cut off. Try again, or ask a shorter "
        "question."
    ),
    "answer_cut_off_cpu": (
        "The local AI model stopped responding partway through, so this answer is cut off. Try again or ask a "
        "shorter question. If this keeps happening, ask your admin about a GPU deployment."
    ),
    "model_busy": (
        "The AI model is busy answering other questions and couldn't take this one in time. Try again in a minute."
    ),
    "model_busy_cpu": (
        "The local AI model is busy answering other questions and couldn't take this one in time. Try again in a "
        "minute. If this happens often, ask your admin about a GPU deployment."
    ),
    "model_unreachable": (
        "PipesHub couldn't connect to the AI model. Try again in a minute; if it keeps happening, ask your admin "
        "to check that the model's server is running."
    ),
    # The run's own budget stopped it (P6.5, LC2FIX): the model call was never made, so no provider failed.
    "budget_exhausted": "This reply stopped because it reached its spending limit.",
    "budget_insufficient": (
        "This reply stopped because its spending limit had too little left for the next step."
    ),
}


def register_answer_error(code: str, message: str) -> None:
    """An error answer code an edition adds (its overlay of ``AnswerErrorCode``) with the words it answers in, for a
    model call that fails with it (``model_call_failure_message``). A code this build has is refused."""
    if code in _USER_MESSAGES and _USER_MESSAGES[code] != message:
        raise ValueError(f"error answer {code!r} is already defined")
    _USER_MESSAGES[code] = message

# A run whose org's MCP servers could not be listed (CPD-7 FB-3): the web app words the code (chatStream.runError).
MCP_UNAVAILABLE = "mcp_unavailable"
_MCP_UNAVAILABLE_MESSAGE = (
    "MCP servers can't be reached right now. Try again in a minute; if it keeps happening, ask your admin."
)

_SIGN_IN_NOT_SET_UP = (
    "The selected AI model signs in with this server's cloud identity, and that isn't set up correctly. Try another "
    "model, or ask a workspace admin to check it in Workspace → AI Models."
)
_SIGN_IN_UNAVAILABLE = (
    "The selected AI model couldn't sign in just now. Try again in a minute; if it keeps happening, ask a workspace "
    "admin to check it in Workspace → AI Models."
)

# An unclassified failure of the model call itself still tells the user more
# than "something went wrong": the model call, not the search, failed.
_MODEL_CALL_FAILURE_MARKERS = ("llm call failed", "transport error")
_MODEL_CALL_FAILED_MESSAGE = (
    "The call to the AI model failed while answering. Please try "
    "again, and if it keeps happening, ask a workspace admin to check the "
    "model in Workspace → AI Models."
)

# Checked before the built-in hints. Each returns `(error_code, user_message)`
# or `None` to pass.
_extra_classifiers: list[Callable[[str], tuple[str, str] | None]] = []


def register_error_classifier(fn: Callable[[str], tuple[str, str] | None]) -> None:
    if fn not in _extra_classifiers:
        _extra_classifiers.append(fn)


_ERROR_PAYLOAD_RE = re.compile(
    r"Error code:\s*\d+\s*-\s*(\{.*\})\s*$",
    re.DOTALL | re.IGNORECASE,
)
# Google's genai SDK: `400 INVALID_ARGUMENT. {...}`. Read only for `error_detail`, so the answers `classify_error`
# words from the OpenAI-shaped form above stay as they were.
_GOOGLE_PAYLOAD_RE = re.compile(r"\b\d{3}\s+[A-Z][A-Z_]+\.\s*(\{.*\})\s*$", re.DOTALL)
# A bare credential a provider can quote back in its answer (`Invalid API key: 0123…cdef`), which has no prefix
# `redact_secrets_in_text` knows: a run of 20+ letters and digits with both in it, or 32+ with `-`/`_` too. A model
# name (`claude-3-5-sonnet-20241022`, `gpt-4o-2024-08-06`) is shorter than either.
_BARE_KEY_RE = re.compile(
    r"\b(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{20,}\b"
    r"|\b(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9][A-Za-z0-9_-]{31,}\b"
)
_MAX_PROVIDER_MESSAGE_LEN = 240
# Provider account metadata that has no business in front of an end user:
# OpenAI-style organization/project ids ("in organization org-abc123 on
# tokens per min") and the account/billing/docs links providers append.
_PROVIDER_ACCOUNT_ID_RE = re.compile(r"\b(?:org|proj|acct|account)[-_][A-Za-z0-9_-]{4,}\b")


def _sanitize_provider_message(message: str) -> str | None:
    text = redact_secrets_in_text(URL_PATTERN.sub("", message))
    text = _PROVIDER_ACCOUNT_ID_RE.sub("[redacted]", text)
    text = " ".join(text.split())
    if not text or "traceback" in text.lower():
        return None
    if len(text) > _MAX_PROVIDER_MESSAGE_LEN:
        text = text[: _MAX_PROVIDER_MESSAGE_LEN - 1] + "…"
    return text


def _extract_provider_message(
    error_msg: str,
    *,
    payloads: tuple[re.Pattern[str], ...] = (_ERROR_PAYLOAD_RE,),
    mask: re.Pattern[str] | None = None,
) -> str | None:
    """Pull the provider's `error.message` out of an OpenAI-shaped error body.

    LangChain wraps these as ``Error code: NNN - {'error': {'message': '...', ...}}``
    (Python dict repr) or the JSON equivalent. Returns ``None`` when nothing
    extractable is present so callers can fall back to the canned string.
    """
    payload_match = next((m for pattern in payloads if (m := pattern.search(error_msg.strip()))), None)
    parsed: object = None
    if payload_match:
        raw = payload_match.group(1)
        try:
            parsed = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
    if isinstance(parsed, dict):
        err = parsed.get("error")
        candidate = None
        if isinstance(err, dict):
            candidate = err.get("message")
        elif isinstance(err, str):
            candidate = err
        if not candidate:
            candidate = parsed.get("message")
        if isinstance(candidate, str) and candidate.strip():
            # Masked whole, before the length cap could cut a key down to a fragment no pattern knows.
            return _sanitize_provider_message(candidate if mask is None else mask.sub("[redacted]", candidate))
    return None


def classify_error(error_msg: str, *, strict_gateway_body: bool = False) -> tuple[str, str]:
    """Returns `(error_code, user_message)` for a raw error string.

    `error_code` is one of `content_filter` / `request_too_large` /
    `quota_exceeded` / `rate_limit` / `auth_error` / `model_not_found` / `invalid_request` / `server_error` /
    `timeout` / `unknown` — checked in this priority order since a single
    message can contain multiple hints (e.g. a Groq 413 body that also
    mentions "rate_limit_exceeded"; the request-too-large classification
    must win because "try again in a moment" is wrong advice for a
    permanently oversized request).
    """
    for fn in _extra_classifiers:
        try:
            hit = fn(error_msg)
        except Exception:
            logger.exception("Error classifier %r failed; skipping it", fn)
            continue
        if hit is not None:
            return hit

    # A gateway that enforces per-user budgets and model access answers with the
    # statuses broken providers use; read before the generic 429/403 hints, whose
    # advice ("wait a minute", "the API key is wrong") would be wrong for these.
    # ``strict_gateway_body``: the text of an exception may quote a document, so a body is read only in the SDK's own
    # "Error code: N - {...}" shape.
    gateway = classify_for_user(error_msg, require_prefix=strict_gateway_body)
    if gateway is not None:
        return gateway

    lower = error_msg.lower()

    if _RECONCILIATION_HINT in lower:
        error_code = "needs_reconciliation"
    elif any(hint in lower for hint in _CONTENT_FILTER_HINTS):
        error_code = "content_filter"
    elif any(hint in lower for hint in _REQUEST_TOO_LARGE_HINTS):
        error_code = "request_too_large"
    elif any(hint in lower for hint in _QUOTA_HINTS):
        error_code = "quota_exceeded"
    elif any(hint in lower for hint in _RATE_LIMIT_HINTS):
        error_code = "rate_limit"
    elif any(hint in lower for hint in _AUTH_HINTS):
        error_code = "auth_error"
    elif any(hint in lower for hint in _MODEL_NOT_FOUND_HINTS):
        error_code = "model_not_found"
    elif any(hint in lower for hint in _INVALID_REQUEST_HINTS):
        error_code = "invalid_request"
    elif any(hint in lower for hint in _SERVER_ERROR_HINTS):
        error_code = "server_error"
    elif any(hint in lower for hint in _TIMEOUT_HINTS):
        error_code = "timeout"
    else:
        error_code = "unknown"

    # A key's failure keeps the canned words even when its text reads as another class (a key named like a hint):
    # the provider can quote the key back, in a shape no mask knows.
    if error_code in ("invalid_request", "request_too_large") and not any(h in lower for h in _KEY_FAILURE_HINTS):
        provider_msg = _extract_provider_message(error_msg)
        if provider_msg:
            prefix = _USER_MESSAGES[error_code].split(".")[0]
            return error_code, f"{prefix}: {provider_msg}"

    if error_code == "unknown" and any(marker in lower for marker in _MODEL_CALL_FAILURE_MARKERS):
        return error_code, _MODEL_CALL_FAILED_MESSAGE

    return error_code, _USER_MESSAGES[error_code]


# Failures someone has to fix in the model's settings or its provider account: an account out of credit, a model
# the endpoint doesn't have, a request the model refuses, a usage limit or model access the gateway enforces, or a
# refusal nothing here recognises. The provider's own words say exactly which, so the answer carries them beside
# its code. A passing failure (rate limit, provider outage, timeout) carries none: waiting fixes it, and its text
# changes from call to call. Nor does a rejected key (`auth_error`): a provider can quote the key back in any shape,
# and only its value, which is not known here, could be masked for sure. Its code already says the key was
# rejected, and the AI model check in Workspace → AI Models shows the provider's reason with the configured
# credentials masked by value.
# What marks a failure as a key's, whatever class its other words give it (a key named like a quota hint): an
# answer whose text has any of these keeps no provider reason either.
_KEY_FAILURE_HINTS = (*_AUTH_HINTS, "api key", "api_key", "apikey", "api-key", "invalid_api_key")
_DETAIL_CODES = frozenset({
    "quota_exceeded",
    "model_not_found",
    "invalid_request",
    "request_too_large",
    "unknown",
    BUDGET_EXCEEDED_CODE,
    MODEL_ACCESS_DENIED_CODE,
})


def error_detail(error_msg: str | None) -> str | None:
    """The provider's own reason for a failure an admin has to fix, for the answer's `errorDetail`.

    The web app words an error answer from its code, in the reader's language; this is what it shows beside
    those words, so the person sees why (`Budget has been exceeded`, `The model gpt-9 does not exist`). Read only
    from the provider's error body (its `error.message`), with links, keys (a bare one too) and account ids
    removed and the length capped. ``None`` for a passing failure, a rejected key, or a body with no message.
    """
    if not error_msg:
        return None
    if classify_error(error_msg)[0] not in _DETAIL_CODES:
        return None
    lower = error_msg.lower()
    if any(hint in lower for hint in _KEY_FAILURE_HINTS):
        return None
    return _extract_provider_message(error_msg, payloads=(_ERROR_PAYLOAD_RE, _GOOGLE_PAYLOAD_RE), mask=_BARE_KEY_RE)


def _status_phrase(status_code: int) -> str | None:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return None


def _sign_in_problem(exc: BaseException) -> CloudIdentityError | CloudIdentityUnavailableError | None:
    """Why a keyless model got no token. The token is asked for inside the SDK's request, which wraps the error."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, (CloudIdentityError, CloudIdentityUnavailableError)):
            return current
        seen.add(id(current))
        # Causes only: an error raised while an earlier one was being handled is a failure of its own.
        current = current.__cause__
    return None


def classify_exception(exc: BaseException) -> tuple[str, str]:
    """`classify_error` for an exception that may already carry a user-facing message.

    A missing model (`LLMNotConfiguredError`) and a deliberate `HTTPException`
    already say what to do; string-matching them would bury that text under a
    canned message (an HTTPException's `str()` even starts with its status code).
    """
    from starlette.exceptions import HTTPException

    from app.agents.mcp.service import MCPInstancesUnavailable
    from app.ai_mode.funnel import ModelNotLocalError
    from app.utils.llm import (  # heavy module; avoid import at load
        LLMNotConfiguredError,
        ModelNotAllowedError,
    )

    if isinstance(exc, ModelNotAllowedError) and exc.answer_code is not None:
        # The rule that refused the model names its own answer; its message says so and what to do.
        return exc.answer_code, str(exc)
    if isinstance(exc, ModelNotLocalError):
        # A Private AI mode refused the model: its own code, so an API or MCP client can tell it from a missing model.
        return exc.code, str(exc)
    if isinstance(exc, LLMNotConfiguredError):
        return "llm_not_configured", str(exc)
    if (sign_in := _sign_in_problem(exc)) is not None:
        # Its own text is written for whoever set the model up, and the model check shows it to them.
        if isinstance(sign_in, CloudIdentityError):
            return "llm_not_configured", _SIGN_IN_NOT_SET_UP
        return "server_error", _SIGN_IN_UNAVAILABLE
    if isinstance(exc, MCPInstancesUnavailable):
        return MCP_UNAVAILABLE, _MCP_UNAVAILABLE_MESSAGE
    if isinstance(exc, PermissionVerificationUnavailableError):
        # Not "no access": the graph could not say, so the reader is told to retry.
        from app.modules.retrieval.retrieval_service import (
            PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
        )

        return "permission_check_unavailable", PERMISSION_CHECK_UNAVAILABLE_MESSAGE
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            detail = detail.get("message")
        # With no detail, starlette fills in the bare status phrase ("Internal Server Error").
        if isinstance(detail, str) and detail.strip() and detail != _status_phrase(exc.status_code):
            return "request_failed", detail
    # A refusal read from the provider's own error object: an error event inside a stream has a body and no text of it.
    refusal = policy_error_from_exception(exc)
    if refusal is not None and refusal.kind is not GatewayPolicyKind.RATE_LIMIT:
        return refusal.error_code, refusal.user_message()
    return classify_error(str(exc), strict_gateway_body=True)


MODEL_BUSY = "model_busy"
MODEL_TIMEOUT = "model_timeout"
MODEL_UNREACHABLE = "model_unreachable"
# Connection failures before any answer, by class name across the model SDKs (any class in the exception's MRO):
# httpx, aiohttp, requests/urllib3 (and botocore, which subclasses them), a refused port, an unknown host.
_CONNECT_FAILURE_NAMES = frozenset({
    "ConnectError", "ConnectTimeout", "ClientConnectorError", "gaierror",
    "ConnectTimeoutError", "NewConnectionError", "EndpointConnectionError",
})
# A model call that ran out of time, by class name: openai/anthropic `APITimeoutError`, requests/urllib3/botocore
# read timeouts, google-api `DeadlineExceeded`, aiohttp `ServerTimeoutError`.
_TIMEOUT_NAMES = frozenset({
    "APITimeoutError", "ReadTimeout", "ReadTimeoutError", "DeadlineExceeded", "ServerTimeoutError",
})


def _named(link: BaseException, names: frozenset[str]) -> bool:
    return any(cls.__name__ in names for cls in type(link).__mro__)


def _answered_status(link: BaseException) -> int | None:
    for status in (
        getattr(link, "status_code", None), getattr(link, "status", None),
        getattr(getattr(link, "response", None), "status_code", None),
    ):
        if isinstance(status, int) and not isinstance(status, bool) and status >= 100:
            return status
    return None


def model_call_failure_kind(exc: BaseException) -> str | None:
    """What a failed model call's exception chain says by its types (never its text): ``model_busy`` (the local
    wire's slot wait, ``local_wire.ModelSlotsBusy``), ``model_unreachable`` (the connection never opened),
    ``model_timeout`` (it ran out of time), or None. A chain that carries an HTTP status was answered by a server,
    so it is none of these. The chat model's transport sets it as the failure's code (``AgentResult.error_code``)."""
    import httpx

    from app.utils.error_class import _chain

    links = list(_chain(exc))
    if any(getattr(link, "code", None) == MODEL_BUSY for link in links):
        return MODEL_BUSY
    if any(_answered_status(link) is not None for link in links):
        return None
    if any(isinstance(link, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError))
           or _named(link, _CONNECT_FAILURE_NAMES) for link in links):
        return MODEL_UNREACHABLE
    if any(isinstance(link, (TimeoutError, httpx.TimeoutException)) or _named(link, _TIMEOUT_NAMES)
           for link in links):
        return MODEL_TIMEOUT
    return None


def model_failure_answer(*, error_code: str | None, cut_off_text: str, cpu: bool) -> tuple[str, str] | None:
    """The error answer for a model call that ran out of time, was cut off or never reached the model, or None for any
    other failure (``classify_error`` words those).

    ``error_code`` is the run's machine code (``AgentResult.error_code``, set from ``model_call_failure_kind`` or
    ``reply_cut_off`` by the chat model's transport), ``cut_off_text`` what the failed call had already shown
    (``TerminalAnswerStreamer.cut_off_answer``), ``cpu`` whether the turn ran in the Private CPU mode.

    - ``model_busy``: every slot of the local model stayed busy past the call's time limit, or the model's stream broke
      for no reason that could be named, or its gateway gave up waiting on it (524; ``LangChainTransport._wrap_error``);
    - ``answer_cut_off``: the model stopped mid-answer; the answer keeps what was shown;
    - ``model_timeout``: it did not start answering in time;
    - ``model_unreachable``: the connection to its server never opened.

    The first three get a ``_cpu`` form in the CPU mode, whose words point at a GPU deployment.
    """
    if error_code == MODEL_UNREACHABLE:
        return MODEL_UNREACHABLE, _USER_MESSAGES[MODEL_UNREACHABLE]
    if error_code == MODEL_BUSY:
        kind = MODEL_BUSY
    elif error_code in (MODEL_TIMEOUT, "answer_cut_off") and cut_off_text.strip():
        kind = "answer_cut_off"
    elif error_code == MODEL_TIMEOUT:
        kind = MODEL_TIMEOUT
    else:
        return None
    if cpu:
        kind = f"{kind}_cpu"
    return kind, _USER_MESSAGES[kind]


def model_call_failure_message(code: str) -> str:
    """The answer for a failed model call already classified as ``code`` (the durable model port journals the
    class, not the provider's text): what ``classify_error`` answers for that call's error."""
    return _MODEL_CALL_FAILED_MESSAGE if code == "unknown" else _USER_MESSAGES[code]


# A provider's error type or code in an error body (OpenAI/Azure `server_error`, Anthropic `overloaded_error`/
# `api_error`) for a failure on its side.
_PROVIDER_SERVER_ERROR_TYPES = frozenset(
    {"server_error", "api_error", "internal_error", "internal_server_error", "overloaded_error", "service_unavailable"}
)
# Network failures by class name, for SDKs that do not subclass OSError or httpx's types (FIX-R2 B4).
_NETWORK_ERROR_NAME_HINTS = (
    "connectionerror", "protocolerror", "readerror", "writeerror", "networkerror", "incompleteread",
)


def _body_fields(exc: BaseException) -> tuple[str, ...]:
    values: list[object] = [getattr(exc, "type", None), getattr(exc, "code", None)]
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        values += [body.get("type"), body.get("code")]
    return tuple(v.lower() for v in values if isinstance(v, str))


def _class_of(exc: BaseException) -> str | None:
    """What one exception in a failed model call's chain says it is, from its status, its provider body and its
    type; ``None`` when it says nothing."""
    from harness_core.models.transports.failures import NETWORK_ERRORS

    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(exc, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        if status == HTTPStatus.REQUEST_TIMEOUT:
            return "timeout"
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            return "rate_limit"
        if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            return "server_error"
    fields = _body_fields(exc)
    if any(hint in field for field in fields for hint in _CONTENT_FILTER_HINTS):
        return "content_filter"
    # OpenAI reports an exhausted account inside an accepted Responses stream as an error event whose message
    # ("You have no credits remaining") names no code; read as the stream's server error below, it was retried
    # and answered "the provider is not responding" instead of the quota.
    if any(field in _QUOTA_HINTS for field in fields):
        return "quota_exceeded"
    if any(field in _PROVIDER_SERVER_ERROR_TYPES for field in fields):
        return "server_error"
    name = type(exc).__name__.lower()
    if isinstance(exc, TimeoutError) or "timeout" in name:
        return "timeout"
    if isinstance(exc, NETWORK_ERRORS) or any(hint in name for hint in _NETWORK_ERROR_NAME_HINTS):
        return "server_error"
    if name == "apierror" and status is None and hasattr(exc, "body"):
        # The SDK's base error with no HTTP status is the provider's error event inside a stream it had already
        # accepted (openai's `Stream`): a refused request is answered with a status before any stream starts.
        return "server_error"
    return None


def classify_model_exception(exc: BaseException) -> str:
    """The error code for a failed model call, as the durable model port acts on it (FIX-R2 B4).

    ``classify_error`` reads the text, which says nothing for a failure whose class is in its type, status or
    body: a server error reported inside an accepted stream, a dropped connection, a read with no message, a
    529. Those read as ``unknown`` and failed the run with no retry; here the exception chain decides them.
    A failure nothing in the chain explains stays ``unknown``.
    """
    code, _ = classify_error(str(exc), strict_gateway_body=True)
    if code != "unknown":
        return code
    refusal = policy_error_from_exception(exc)
    if refusal is not None and refusal.kind is not GatewayPolicyKind.RATE_LIMIT:
        return refusal.error_code
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        found = _class_of(current)
        if found is not None:
            return found
        current = current.__cause__ or current.__context__
    return "unknown"
def run_error_text(result: object) -> str | None:
    """What a run's user-facing answer is classified from: the raw text behind `AgentResult.error` (`error_detail`),
    else `error`. Duck-typed: a result that keeps no raw text (a stub, an older result type) gives its `error`."""
    return getattr(result, "error_detail", None) or getattr(result, "error", None)


__all__ = [
    "MCP_UNAVAILABLE",
    "classify_error",
    "classify_exception",
    "classify_model_exception",
    "error_detail",
    "model_call_failure_message",
    "model_call_failure_kind",
    "model_failure_answer",
    "register_error_classifier",
    "run_error_text",
]
