"""Drains a chat SSE stream into one terminal outcome for the non-streaming
routes (`chatbot.py::askAI`, `agent.py::chat`).

Both routes run the exact pipeline their `/stream` sibling runs and only
differ in how the result leaves the process, so the pipeline is never
duplicated -- only the framing is undone here.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastapi.responses import JSONResponse

from app.agents.agent_loop.protocol.agui import AGUIEventType
from app.core.org_context import spawn_in_request
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, Awaitable, Callable, Iterator

_COMPLETION_EVENTS = frozenset({"complete", AGUIEventType.RUN_FINISHED.value})
_ERROR_EVENTS = frozenset({"error", AGUIEventType.RUN_ERROR.value})

NO_RESPONSE_MESSAGE = "The assistant did not produce a response. Please try again."
CLIENT_DISCONNECTED_MESSAGE = "The request was cancelled before the answer finished."
RUN_DEADLINE_MESSAGE = "The answer took too long and was stopped. Please send your message again."
# A backstop: Node's non-streaming call gives up first (its own deadline, 90 s by
# default) and the run stops as a disconnect. This bound holds when the caller
# does not: a raised Node deadline, or a client that never aborts. It stays under
# fetch's default headersTimeout (300 s), past which a reply is dropped unexplained.
NON_STREAMING_RUN_DEADLINE_S = 270.0
# Past the deadline the stream's cleanup gets this long: a cleanup that stalls
# must not hold the reply the deadline exists to send.
DEADLINE_CLOSE_TIMEOUT_S = 5.0

logger = logging.getLogger(__name__)

# User-facing codes from `error_classification.classify_exception` and the
# chat routes. Node only shows the message of a sub-500 reply, so codes whose
# message tells the user what to do map below 500; the rest stay generic.
_ERROR_CODE_STATUS: dict[str, int] = {
    "invalid_request": 400,
    "request_failed": 400,
    "request_too_large": 413,
    "content_filter": 422,
    # The selection cannot be searched as asked; the message says what to change.
    "selection_too_large": 422,
    "selection_not_ready": 422,
    # Nothing in the chosen sources is readable: the message says so at once.
    "selection_empty": 422,
    "accessible_records_not_found": 422,
    # The AI model's settings need an admin's fix; retrying the request cannot help.
    "auth_error": 424,
    "model_not_found": 424,
    "llm_not_configured": 424,
    # A Private AI mode refused the model (`funnel.ModelNotLocalError`): an admin's fix, as a missing model is.
    "AI_MODE_PLACEMENT_REFUSED": 424,
    "llm_initialization_failed": 424,
    "toolset_config_missing": 424,
    "mcp_server_config_missing": 424,
    "rate_limit": 429,
    "quota_exceeded": 429,
    "budget_exceeded": 429,
    # The run's own spending limit stopped it (P6.5): like `budget_exceeded`, the caller's limit, not a fault.
    "budget_exhausted": 429,
    "budget_insufficient": 429,
    # A tool action must be reconciled by an admin before the run can go on: retrying cannot help.
    "needs_reconciliation": 409,
    "model_access_denied": 403,
    "server_error": 502,
    "timeout": 504,
    # A model call ran out of time before or while it answered (the `_cpu` forms name a GPU deployment as the fix).
    "model_timeout": 504,
    "model_timeout_cpu": 504,
    "answer_cut_off": 504,
    "answer_cut_off_cpu": 504,
    # Every slot of the local model stayed busy past the call's time limit: retrying later can help.
    "model_busy": 503,
    "model_busy_cpu": 503,
    # The connection to the model's server never opened.
    "model_unreachable": 502,
    "client_disconnected": 499,
}
_DEFAULT_ERROR_STATUS = 500


@dataclass(frozen=True)
class SSEFrame:
    event: str
    data: Any


class SSEFrameParser:
    """Incremental `event:`/`data:` parser. Buffers across chunks, so a frame
    split over two `body_iterator` chunks is parsed once it is whole."""

    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, chunk: str | bytes) -> Iterator[SSEFrame]:
        text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
        self._buffer += text.replace("\r\n", "\n")
        *blocks, self._buffer = self._buffer.split("\n\n")
        for block in blocks:
            parsed = _parse_block(block)
            if parsed is not None:
                yield parsed

    def flush(self) -> Iterator[SSEFrame]:
        """A stream may end without the final blank line."""
        remainder, self._buffer = self._buffer, ""
        parsed = _parse_block(remainder)
        if parsed is not None:
            yield parsed


def _parse_block(block: str) -> SSEFrame | None:
    event_name: str | None = None
    data_lines: list[str] = []
    for line in block.split("\n"):
        if line.startswith("event:"):
            event_name = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:"):].removeprefix(" "))
    if event_name is None or not data_lines:
        return None
    try:
        return SSEFrame(event_name, json.loads("\n".join(data_lines)))
    except json.JSONDecodeError:
        return None


@dataclass(frozen=True)
class StreamOutcome:
    completion: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    # The root run's custom events the caller asked to keep, in stream order: a
    # streamed run hands them to Node as they happen, a collected one with its answer.
    events: tuple[dict[str, Any], ...] = field(default=())

    def to_response(self) -> JSONResponse:
        if self.completion is not None:
            content = {**self.completion, "events": list(self.events)} if self.events else self.completion
            code = self.completion.get("errorCode")
            if self.completion.get("answerMatchType") == "Error" and isinstance(code, str):
                # The run ended on an error answer: its status says so, and the whole answer goes back so Node saves
                # it as the stream path does (parts, tool names, provenance). `code`/`message` as `_error_response`.
                return JSONResponse(
                    status_code=_status_for_error({}, code),
                    content={**content, "code": code, "message": self.completion.get("answer")},
                )
            return JSONResponse(content=content)
        if self.error is not None:
            return _error_response(self.error)
        return _error_response({"message": NO_RESPONSE_MESSAGE, "code": "no_response"})


def _error_response(error: dict[str, Any]) -> JSONResponse:
    code = error.get("code") if isinstance(error.get("code"), str) else None
    details = error.get("details")
    return JSONResponse(
        status_code=_status_for_error(error, code),
        content={
            "status": "error",
            "code": code or "unknown",
            "message": error.get("message") or error.get("error") or NO_RESPONSE_MESSAGE,
            "searchResults": [],
            "records": [],
            # What the client needs to offer a fix, as the streamed error frame carries it.
            **({"details": details} if isinstance(details, dict) else {}),
            # The error answer's label, which Node saves on its error row and never returns.
            **({"provenance": error["provenance"]} if isinstance(error.get("provenance"), dict) else {}),
        },
    )


def _status_for_error(error: dict[str, Any], code: str | None) -> int:
    explicit = error.get("status_code")
    if isinstance(explicit, int) and 400 <= explicit <= 599:
        return explicit
    return error_status(code)


def error_status(code: str | None) -> int:
    """The HTTP status for a chat error code: the reader's to fix below 500, else ours (500 for a code not listed)."""
    return _ERROR_CODE_STATUS.get(code or "", _DEFAULT_ERROR_STATUS)


def _completion_from(frame: SSEFrame) -> dict[str, Any] | None:
    if frame.event == AGUIEventType.RUN_FINISHED.value:
        result = frame.data.get("result")
        return result if isinstance(result, dict) else None
    return frame.data


def _kept_event(frame: SSEFrame, keep: frozenset[str]) -> dict[str, Any] | None:
    """`{name, value}` of a custom event named in `keep`, in either protocol."""
    if frame.event == AGUIEventType.CUSTOM.value:
        name, value = frame.data.get("name"), frame.data.get("value")
    else:
        name, value = frame.event, frame.data
    return {"name": name, "value": value} if isinstance(name, str) and name in keep else None


# Closes still running past their allowance: held so they are not collected before they finish.
_PENDING_CLOSES: set[asyncio.Task[Any]] = set()


def _close_finished(close: asyncio.Task[Any]) -> None:
    """Retire a close, in time or late: a failure is logged without its text, so asyncio never reports it unretrieved."""
    _PENDING_CLOSES.discard(close)
    if close.cancelled():
        return
    error = close.exception()
    if error is not None:
        # A warning: the reply was already chosen; the text can echo what the run was sent.
        log_failure(logger, "chat.run_close_failed", error, level=logging.WARNING, include_error_text=False)


async def _close_within_allowance(aclose: Callable[[], Awaitable[Any]]) -> None:
    """Close the stream after the deadline without letting its cleanup hold the reply.

    `wait_for` would wait for a cancelled close to finish its own teardown, so the close
    runs as a task: past the allowance it is left to finish in the background. A close
    that fails is logged, so the outcome already chosen still goes back.
    """
    async def _close() -> None:
        # An async generator's `aclose()` is an awaitable, not a coroutine a task can run directly.
        await aclose()

    close = spawn_in_request(_close(), name="chat.run_close")
    done, _ = await asyncio.wait({close}, timeout=DEADLINE_CLOSE_TIMEOUT_S)
    if not done:
        _PENDING_CLOSES.add(close)
        close.add_done_callback(_close_finished)
        log_event(
            logger, "chat.run_close_timeout", level=logging.WARNING,
            close_timeout_s=DEADLINE_CLOSE_TIMEOUT_S,
        )
        return
    _close_finished(close)


async def collect_stream_outcome(
    body_iterator: AsyncIterable[str | bytes],
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    keep_events: frozenset[str] = frozenset(),
    deadline_s: float | None = None,
) -> StreamOutcome:
    """Consumes the whole stream and returns its root run's LAST terminal frame.

    Frames carrying `parentRunId` belong to sub-agents: their RUN_ERROR is
    handed back to the parent as a tool result and the parent still answers,
    so only root frames decide the outcome. The last root frame wins both
    ways: a RUN_ERROR after RUN_FINISHED means the answer was not saved, and
    a graceful RUN_FINISHED after a RUN_ERROR (see `agui_emitter.py`) is the
    run's real result.

    `is_disconnected` is checked between chunks so a caller that gave up
    stops the agent loop instead of leaving it to run to completion unseen.
    The iterator is always closed, which runs the generator's own cleanup.

    `keep_events` names the root run's custom events that go back with the
    answer (`StreamOutcome.events`); every other one is dropped as before.

    `deadline_s` bounds the whole run: past it the stream is cancelled, which
    stops the agent loop as a disconnect does, and the outcome is a `timeout`
    error unless the run had already ended with an answer or an error.
    """
    parser = SSEFrameParser()
    completion: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    events: list[dict[str, Any]] = []

    def absorb(frames: Iterator[SSEFrame]) -> None:
        nonlocal completion, error
        for frame in frames:
            if not isinstance(frame.data, dict) or frame.data.get("parentRunId") is not None:
                continue
            kept = _kept_event(frame, keep_events) if keep_events else None
            if kept is not None:
                events.append(kept)
            elif frame.event in _COMPLETION_EVENTS:
                result = _completion_from(frame)
                if result is not None:
                    completion, error = result, None
            elif frame.event in _ERROR_EVENTS:
                completion, error = None, frame.data

    iterator = body_iterator.__aiter__()
    deadline = asyncio.timeout(deadline_s)
    try:
        async with deadline:
            async for chunk in iterator:
                absorb(parser.feed(chunk))
                if completion is None and is_disconnected is not None and await is_disconnected():
                    return StreamOutcome(
                        error={"message": CLIENT_DISCONNECTED_MESSAGE, "code": "client_disconnected"},
                    )
            absorb(parser.flush())
    except TimeoutError:
        if not deadline.expired():
            raise
        log_event(
            logger, "chat.run_deadline", level=logging.WARNING,
            deadline_s=deadline_s, answered=completion is not None, failed=error is not None,
        )
        if completion is None and error is None:
            return StreamOutcome(error={"message": RUN_DEADLINE_MESSAGE, "code": "timeout"})
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            if deadline.expired():
                await _close_within_allowance(aclose)
            else:
                await aclose()
    return StreamOutcome(completion=completion, error=error, events=tuple(events))


__all__ = [
    "SSEFrame",
    "SSEFrameParser",
    "StreamOutcome",
    "collect_stream_outcome",
    "NO_RESPONSE_MESSAGE",
    "NON_STREAMING_RUN_DEADLINE_S",
    "RUN_DEADLINE_MESSAGE",
]
