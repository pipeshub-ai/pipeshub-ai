"""`TranscriptCollector`: assembles the ordered, typed `MessagePart`
transcript of one request's agent activity — text, reasoning, tool calls,
and sub-agent delegation — for persistence and reload rendering (the
"Parts-Based Agent Message Transcript" plan).

Wired in as an `EventEmitter` sibling of `AGUIEventEmitter` (see
`factory.py::_build_event_emitter`), composed via `CompositeEmitter` so
BOTH see every `AgentEvent` the shared `AgentRuntime.event_emitter` fans
out — root AND every child agent's, distinguished only by
`event.run_context.parent_run_id` (same identity `AGUIEventEmitter`'s
docstring explains). This is deliberately NOT built by replaying
`agent.stream(goal)`'s own generator (what `TerminalAnswerStreamer`
consumes in `stream_bridge.py`): that generator only ever carries the
ROOT run's events (see `agent/streaming.py::stream()`), so a collector
built that way would silently miss every sub-agent's activity.

Matches AG-UI ALIAS event types for the same occurrences `AGUIEventEmitter`
reacts to (`RUN_STARTED`/`RUN_FINISHED`/`TOOL_CALL_START`/`TOOL_CALL_END`)
and the same DIRECT types for turn-text/reasoning (`TEXT_MESSAGE_*`,
`REASONING_MESSAGE_*`) — both legacy and AG-UI-aliased events fire for the
same occurrence (`AG_UI_ALIASES` in `app/agent_loop_lib/ag_ui.py`), so matching only
the alias side (exactly like `AGUIEventEmitter` does) avoids collecting
every tool call / run lifecycle event twice.

Full external tool results are never stored here beyond the bounded
preview (`RESULT_PREVIEW_CHARS`) `agent_loop_lib/agent/tool_loop.py`
truncates `TOOL_RESULT` payloads to before emission — this collector only
ever sees that already-bounded preview, never the raw tool output, so
"don't store full external tool results" holds by construction. A tool's
small view of its result (`resultView`, a table or a record's fields) is
kept too, within a per-reply budget (`result_views.py`).
"""

from __future__ import annotations

import json
import logging
import re
from itertools import count, takewhile
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from app.agent_loop_lib.agent.tool_loop import RESULT_PREVIEW_CHARS
from app.agent_loop_lib.events.base import EventEmitter, EventType, ToolCallStatus
from app.agents.agent_loop.protocol.result_views import ResultViewBudget
from app.agents.agent_loop.server_lists import without_list_offer
from app.edition import TOOL_ARGS_PREVIEW_CHARS
from app.utils.citations import (
    kept_citation_link_text,
    rewrite_request_refs,
    sub_in_order,
)
from app.web.own_files import hide_storage_signatures

# Matches [text](url) where text is NOT one or two digits (already-numbered
# citations are left alone; a longer number is a figure, "[527](ref1) tickets") and the target is a citation reference:
#   - tiny ref:   [source](ref5)  or  [source](https://ref5.xyz)  -> group "ref"
#   - record URL: [source](https://host/record/{uuid}/preview#blockIndex=N)  -> group "record"
# The tiny-ref path is the primary one (TINY_URL_THRESHOLD=0 aliases all URLs).
# One pattern, so a link sees every earlier one already rewritten.
_NON_NUMBERED_CITATION_LINK_RE = re.compile(
    r'\[(?!\d{1,2}\])([^\]]*)\]\(('
    r'(?:https?://)?ref(?P<ref>\d+)(?:\.xyz/?)?[^)]*'
    r'|[^)]*\/record\/(?P<record>[a-f0-9-]+)[^)]*'
    r')\)'
)

_NUMBERED_LINK_RE = re.compile(r'\[(\d+)\]\(')

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from app.agent_loop_lib.core.context import RunContext
    from app.agent_loop_lib.events.base import AgentEvent

__all__ = ["MessagePart", "TranscriptCollector", "request_refs", "saved_args", "saved_text", "serialize_tool_args"]

logger = logging.getLogger(__name__)

# Tool args are already bounded by whatever the model produced this turn;
# this is a defensive cap, not the primary truncation mechanism (that's
# tool_loop.py's result preview, which the result cap matches). The args cap is
# the edition's, so a deployment can keep longer arguments in full.
_MAX_TOOL_ARGS_CHARS = TOOL_ARGS_PREVIEW_CHARS
_MAX_TOOL_RESULT_CHARS = RESULT_PREVIEW_CHARS

# Longest single argument value kept verbatim. Anything longer is shortened
# in place, leaving the surrounding JSON intact — see `serialize_tool_args`.
_MAX_ARG_VALUE_CHARS = 1200

# A URL that runs to the end of a preview's head: cutting there would leave a shorter URL that can
# name a different block ("blockIndex=1" of "=12").
_URL_AT_END_RE = re.compile(r"https?://[^\s\"'<>()\[\]]*\Z")
_URL_END_CHARS = frozenset(" \t\n\"'<>()[]")


def _head_outside_url(text: str, size: int) -> str:
    """The first `size` characters of `text`, shorter if they would end inside a URL."""
    head = text[:size]
    url = _URL_AT_END_RE.search(head)
    if url is not None and size < len(text) and text[size] not in _URL_END_CHARS:
        return head[: url.start()]
    return head


def _is_hidden_tool(name: object) -> bool:
    """Tools whose arguments and results are kept elsewhere, not in the transcript."""
    from app.modules.agents.chat_extension import get_chat_extension

    suffixes = get_chat_extension().transcript_hidden_tool_suffixes()
    return bool(suffixes) and isinstance(name, str) and name.endswith(suffixes)


def serialize_tool_args(args: object) -> str:
    """Serialize tool arguments to JSON that always parses, however large the
    inputs were.

    The Node gateway rebuilds a previous turn's tool calls by running
    `JSON.parse` over this string
    (`enterprise_search/utils/utils.ts::toolResultsFromParts`) and, on
    failure, silently drops the arguments. Truncating the finished JSON at a
    byte offset produces exactly that failure, so a `run_code` program over
    the cap did not reach the next turn shortened — it vanished, taking the
    language and package list with it, and the model rewrote from scratch
    instead of editing.

    So the truncation happens per VALUE, before serialization, and says so:
    a caller that reads a prefix believing it is the whole program is the
    other way this goes wrong. The full source of a `run_code` call is
    durable anyway as its CODE artifact — this transcript only has to stay
    honest about being a summary.

    `AGUIEventEmitter` sends it as the live `TOOL_CALL_ARGS` frame's
    `argsPreview`, so the open session cuts a value where a reload does; the
    saved copy also stores this request's citation refs as URLs (`_durable_args`).
    """
    if not isinstance(args, dict):
        args = {"value": args}

    shortened: dict[str, object] = {}
    for key, value in args.items():
        if isinstance(value, str) and len(value) > _MAX_ARG_VALUE_CHARS:
            shortened[str(key)] = (
                f"{_head_outside_url(value, _MAX_ARG_VALUE_CHARS)}"
                f"… [truncated, {_MAX_ARG_VALUE_CHARS} of {len(value)} chars]"
            )
        else:
            shortened[str(key)] = value

    serialized = json.dumps(shortened, default=str)
    if len(serialized) <= _MAX_TOOL_ARGS_CHARS:
        return serialized

    # Still oversized: many arguments, each under the per-value cap. Drop
    # whole entries (never a partial one) until it fits, so the result stays
    # parseable, and record how many went.
    keys = list(shortened)
    while keys and len(serialized) > _MAX_TOOL_ARGS_CHARS:
        dropped = keys.pop()
        del shortened[dropped]
        shortened["__truncated__"] = f"{len(args) - len(keys)} argument(s) omitted"
        serialized = json.dumps(shortened, default=str)
    return serialized


class MessagePart(TypedDict, total=False):
    type: Literal["text", "reasoning", "tool_call", "sub_agent", "mcp_sign_in", "context_compacted", "notice", "dashboard_proposal", "user_input"]
    # On a `dashboard_proposal` part (`actions/dashboards/tools.py`): a dashboard suggested to the person who asked. Theirs
    # alone: no other reader of the answer is given it, nor a later model.
    proposalId: str
    definition: dict[str, Any]
    # On a `notice` part: what the run went without (`item`, an MCP server's name), why, and where to fix it.
    code: str
    item: str
    reason: str
    instance: str
    # On the `user_input` part: the question's number among those the run read midway.
    messageSeq: int
    # On the `mcp_sign_in` part (`mcp_sign_in.py`): the servers to sign in to again.
    servers: list[dict[str, Any]]
    # On the `context_compacted` part: the durable timeline's view of a reduction (QAFIX4), the chat's row.
    compacted: dict[str, Any]
    content: str
    toolCallId: str
    toolName: str
    displayName: str
    args: str
    argsSummary: str
    status: Literal["running", "completed", "failed", "blocked", "awaiting_approval"]
    resultPreview: str
    resultSummary: str
    errorCode: str
    nothingSent: bool
    # A small table / field list of the result for the tool card (`Tool.result_view`).
    resultView: dict[str, Any]
    artifactId: str
    # A call waiting for a person's approval: what the approval card shows.
    approval: dict[str, Any]
    # A call a person approved on a card, or one that acts outside the chat and ran without a card.
    approved: bool
    # How a call that waited for approval was settled: allowed, declined or expired.
    approvalAnswer: Literal["allowed", "declined", "expired"]
    # Why an allowed call didn't run, which the card says (`tool_approvals.Outcome.reason`).
    approvalReason: Literal["access_lost"]
    runId: str
    roleName: str
    parts: list["MessagePart"]
    # Set ONLY on the one root-level `text` part `replace_final_text` swaps
    # in — the citation-normalized/fallback/error text that IS
    # `completion_data["answer"]`. Every other root `text` part is, by
    # construction, an abandoned preamble turn (narration) — see the
    # "Cursor-Style Agent Transparency" plan. Never set on child (sub-agent)
    # text parts: nothing marks those, since a delegate's own final answer
    # has no separate answer surface to deduplicate against (rendered in
    # full by `SubAgentGroup` on the frontend).
    isFinal: bool


def request_refs(tool_state: Mapping[str, Any]) -> Mapping[str, str] | None:
    """This request's citation refs and the URLs they stand for, read at call
    time: the mapper in `tool_state` can be replaced mid-request."""
    mapper = tool_state.get("citation_ref_mapper")
    return mapper.ref_to_url if mapper is not None else None


def saved_text(text: str, ref_to_url: Mapping[str, str] | None, cap: int | None = None) -> tuple[str, int, int]:
    """`text` as a saved part keeps it: this request's citation refs replaced by
    their URLs, within `cap` characters and never ending inside a URL. Returns
    the counts of refs expanded and made uncitable too.

    A signed storage link loses its signature: the stored step outlives the link's purpose,
    and later turns read the step's summary, not this copy."""
    text, expanded, unresolved = rewrite_request_refs(without_list_offer(text), ref_to_url)
    text = hide_storage_signatures(text)
    if cap is not None and len(text) > cap:
        text = _head_outside_url(text, cap - 1) + "…"
    return text, expanded, unresolved


def saved_args(args: object, ref_to_url: Mapping[str, str] | None) -> tuple[str, int, int]:
    """Tool arguments as a saved part keeps them: refs replaced in every string value before any value is cut,
    so a cut ref ("ref1" of "ref12") is never resolved as a shorter one."""
    counts = [0, 0]

    def _walk(value: object) -> object:
        if isinstance(value, str):
            text, expanded, unresolved = rewrite_request_refs(value, ref_to_url)
            counts[0] += expanded
            counts[1] += unresolved
            return hide_storage_signatures(text)
        if isinstance(value, dict):
            return {key: _walk(item) for key, item in value.items()}
        if isinstance(value, list):
            return [_walk(item) for item in value]
        return value

    return serialize_tool_args(_walk(args)), counts[0], counts[1]


class TranscriptCollector(EventEmitter):
    """One instance per request/run tree (see `AgentContext.transcript_
    collector`) — mirrors `AGUIEventEmitter`'s per-request lifetime and
    `run_id`-keyed bookkeeping exactly, just building `MessagePart`s
    instead of wire frames."""

    def __init__(self, ref_to_url: Callable[[], Mapping[str, str] | None] | None = None) -> None:
        """`ref_to_url` reads this request's citation refs when a tool part is
        saved: the saved text is replayed to later requests, which number
        their refs afresh, so each ref is stored as the URL it stands for."""
        self._ref_to_url = ref_to_url
        self.parts: list[MessagePart] = []
        # run_id -> the ordered list this run's own parts append to: the
        # top-level `self.parts` for the root run, or a parent `sub_agent`
        # part's own `parts` list for a child run.
        self._containers: dict[str, list[MessagePart]] = {}
        # (run_id, kind) -> the open text/reasoning part still accumulating
        # content, kind in {"text", "reasoning"} — mutated in place since
        # it's the SAME dict object already appended to its container.
        self._open_turn_parts: dict[tuple[str, str], MessagePart] = {}
        # toolCallId -> the open tool_call part, resolved at TOOL_CALL_END.
        self._open_tool_calls: dict[str, MessagePart] = {}
        # run_id -> its last ended text part and that part's text before
        # `_prenormalize_source_citations`, so a reply continued after the
        # output-token limit is rejoined from the model's own text.
        self._last_text: dict[str, tuple[MessagePart, str]] = {}
        # run_id -> the text part the run's latest model call starts at, kept after its message
        # ends so a reply a hook overrules can still be dropped.
        self._model_call_start: dict[str, MessagePart] = {}
        # The root run's id, so a final text part written after a retracted call names it as a streamed one does.
        self._root_run_id: str | None = None
        self._view_budget = ResultViewBudget()

    async def emit(self, event: "AgentEvent") -> None:
        self._collect(event)

    def record_context_compacted(self, compacted: dict[str, Any]) -> None:
        """The answer's "Context compacted" row, saved first among its parts as the live frame shows it, once per
        reply: the frontend renders one row per answer, the first reduction's."""
        if any(part.get("type") == "context_compacted" for part in self.parts):
            return
        self.parts.insert(0, {"type": "context_compacted", "compacted": compacted})

    def record_user_input(self, seq: int, content: str) -> None:
        """A question the run read midway, saved where it was read: after the steps before it, so a reload shows it there."""
        part: MessagePart = {"type": "user_input", "content": content, "messageSeq": seq}
        if self._root_run_id is not None:
            part["runId"] = self._root_run_id
        self.parts.append(part)

    def _final_text_part(self, content: str) -> MessagePart:
        part: MessagePart = {"type": "text", "content": content}
        if self._root_run_id is not None:
            part["runId"] = self._root_run_id
        part["isFinal"] = True
        return part

    def append_final_text(self, content: str) -> None:
        """Adds the final answer after the text already streamed instead of replacing it: a
        turn that ended waiting for approval keeps what the model said before it asked."""
        self.parts.append({"type": "text", "content": content, "isFinal": True})

    def replace_final_text(self, content: str) -> None:
        """Swaps the ROOT run's last streamed `text` part for the
        citation-normalized final answer — mirrors how `AnswerFinalizer`
        corrects the streamed answer at completion (see `respond.py`).
        Only ever touches top-level parts: a sub-agent's own final text is
        never the thing being finalized here.

        Marks that part `isFinal` so the frontend can render every OTHER
        root `text` part as narration (Cursor-style "Let me check X
        first...") while skipping this one — it's already rendered via
        `AnswerContent`/`displayContent`, not the activity timeline. See
        `MessagePart.isFinal`'s docstring."""
        for part in reversed(self.parts):
            if part.get("type") == "text":
                part["content"] = content
                part["isFinal"] = True
                return
        # No streamed text turn reached this point (e.g. the very first
        # model turn produced neither tool calls nor text before the
        # empty-answer/error fallback) — append one so the final answer is
        # still represented in the transcript.
        self.parts.append(self._final_text_part(content))

    @staticmethod
    def _prenormalize_source_citations(text: str) -> str:
        """Convert ``[source](refN)`` / ``[source](/record/…)`` → ``[N](…)``,
        keeping descriptive link text in front of the badge.

        During streaming the LLM emits ``[source](ref5)`` (or the tiny-URL
        variant ``[source](https://ref5.xyz)``) instead of ``[N](url)``.
        The full ``normalize_citations_and_chunks`` pipeline runs at the end
        of the agent loop, but narration parts are already visible on the
        frontend before that.  This lightweight pass assigns a provisional
        citation number so the frontend renders badges, not raw links.

        Already-numbered links ``[N](url)`` are left untouched (the negative
        lookahead ``(?!\\d{1,2}\\])`` skips them).  The full normalization at the
        end may reassign numbers for cross-part consistency — that's fine;
        the persisted data always uses the final numbering.
        """
        seen: dict[str, int] = {}
        # Badges count from 1 without a gap, so badge 100 stands beside 1 to 99; a figure does not.
        numbers = set(_NUMBERED_LINK_RE.findall(text))
        badges = set(takewhile(numbers.__contains__, map(str, count(1))))

        def _badge(m: re.Match[str], written: str, num: int, url: str) -> str:
            kept = kept_citation_link_text(m.group(1), written, (m.group('ref') or '',))
            return f"{kept} [{num}]({url})" if kept else f"[{num}]({url})"

        def _replacer(m: re.Match[str], written: str) -> str:
            if m.group(1) in badges:
                return m.group(0)
            key = f"ref{m.group('ref')}" if m.group('ref') is not None else m.group('record')
            if key not in seen:
                seen[key] = len(seen) + 1
            return _badge(m, written, seen[key], m.group(2))

        return sub_in_order(_NON_NUMBERED_CITATION_LINK_RE, text, _replacer)

    def _detach_last_text(self, container: list[MessagePart], run_id: str) -> str:
        """Removes `run_id`'s last ended text part (a reply cut off at the
        output-token limit) and returns its raw text, for the part that
        continued it to absorb. Left in place, the cut-off part would be the
        last text part but one, which the frontend renders as narration."""
        last = self._last_text.pop(run_id, None)
        if last is None:
            return ""
        part, raw = last
        for i, existing in enumerate(container):
            if existing is part:
                del container[i]
                return raw
        return ""

    def _refs(self) -> Mapping[str, str] | None:
        return self._ref_to_url() if self._ref_to_url is not None else None

    @staticmethod
    def _log_rewrites(expanded: int, unresolved: int, tool_call_id: str) -> None:
        if expanded or unresolved:
            logger.info(
                "transcript: stored %d citation ref(s) as URLs, %d made uncitable (tool_call_id=%s)",
                expanded, unresolved, tool_call_id,
            )

    def _durable(self, text: str, tool_call_id: str, cap: int | None = None) -> str:
        text, expanded, unresolved = saved_text(text, self._refs(), cap)
        self._log_rewrites(expanded, unresolved, tool_call_id)
        return text

    def _durable_args(self, args: object, tool_call_id: str) -> str:
        saved, expanded, unresolved = saved_args(args, self._refs())
        self._log_rewrites(expanded, unresolved, tool_call_id)
        return saved

    def _container_for(self, run_id: str) -> list[MessagePart]:
        return self._containers.setdefault(run_id, self.parts)

    def _collect(self, event: "AgentEvent") -> None:
        run_ctx: "RunContext" = event.run_context
        payload = event.payload
        run_id = run_ctx.run_id
        parent_run_id = run_ctx.parent_run_id
        is_child = parent_run_id is not None

        if event.event_type == EventType.RUN_STARTED:
            if not is_child:
                self._containers[run_id] = self.parts
                self._root_run_id = run_id
                return
            sub_agent_part: MessagePart = {
                "type": "sub_agent", "runId": run_id, "roleName": run_ctx.role_name, "parts": [],
            }
            self._container_for(parent_run_id).append(sub_agent_part)
            self._containers[run_id] = sub_agent_part["parts"]
            return

        if event.event_type in (EventType.RUN_FINISHED, EventType.RUN_ERROR):
            # Nothing to close structurally (the sub_agent part is already
            # in its parent's list) — just drop the now-dead container
            # mapping so a reused run_id (shouldn't happen, but cheap to
            # guard) can't silently append into a finished run's timeline.
            self._containers.pop(run_id, None)
            return

        if event.event_type == EventType.TOOL_CALL_START:
            tool_call_id = payload.get("tool_call_id") or f"call_{event.event_id[:12]}"
            tool_name = payload.get("tool", "tool")
            part: MessagePart = {
                "type": "tool_call",
                "toolCallId": tool_call_id,
                "toolName": tool_name,
                "args": "{}" if _is_hidden_tool(tool_name) else self._durable_args(payload.get("args", {}), tool_call_id),
                "status": "running",
                "runId": run_id,
            }
            display_name = payload.get("display_name")
            if isinstance(display_name, str):
                part["displayName"] = display_name
            args_summary = payload.get("args_summary")
            if isinstance(args_summary, str):
                part["argsSummary"] = hide_storage_signatures(args_summary)
            if payload.get("approved") is True:
                part["approved"] = True
            if payload.get("approval_answer") in ("allowed", "declined", "expired"):
                part["approvalAnswer"] = payload["approval_answer"]
            if payload.get("approval_reason") == "access_lost":
                part["approvalReason"] = "access_lost"
            self._container_for(run_id).append(part)
            self._open_tool_calls[tool_call_id] = part
            return

        if event.event_type == EventType.TOOL_CALL_ALLOWED:
            part = self._open_tool_calls.get(payload.get("tool_call_id") or "")
            if part is not None:
                part["approved"] = True
            return

        if event.event_type == EventType.TOOL_CALL_END:
            tool_call_id = payload.get("tool_call_id") or ""
            part = self._open_tool_calls.pop(tool_call_id, None)
            if part is None:
                return
            # Same disambiguation `AGUIEventEmitter._translate` uses: both
            # TOOL_RESULT and TOOL_BLOCKED alias to TOOL_CALL_END, and only
            # `payload["status"]` (set by the producer — see `ToolCallStatus`)
            # says which one this actually was.
            if payload.get("status") in (ToolCallStatus.BLOCKED, ToolCallStatus.AWAITING_APPROVAL):
                part["status"] = "blocked" if payload.get("status") == ToolCallStatus.BLOCKED else "awaiting_approval"
                part["resultPreview"] = str(payload.get("reason", ""))[:_MAX_TOOL_RESULT_CHARS]
                if part["status"] == "awaiting_approval" and isinstance(payload.get("approval"), dict):
                    # Kept with the conversation, so the card is there after a reload too.
                    part["approval"] = payload["approval"]
            elif _is_hidden_tool(part.get("toolName")):
                part["status"] = "failed" if payload.get("is_error") else "completed"
                part["resultPreview"] = ""
            else:
                part["status"] = "failed" if payload.get("is_error") else "completed"
                part["resultPreview"] = self._durable(
                    str(payload.get("content", "")), tool_call_id, _MAX_TOOL_RESULT_CHARS,
                )
                error_code = payload.get("error_code")
                if isinstance(error_code, str) and error_code:
                    part["errorCode"] = error_code
                if payload.get("nothing_sent"):
                    part["nothingSent"] = True
                result_summary = payload.get("result_summary")
                if isinstance(result_summary, str):
                    part["resultSummary"] = self._durable(result_summary, tool_call_id)
                if result_view := self._view_budget.admit(payload.get("result_view")):
                    part["resultView"] = result_view
                artifact_id = payload.get("artifact_id")
                if isinstance(artifact_id, str):
                    part["artifactId"] = artifact_id
            return

        if event.event_type == EventType.TEXT_MESSAGE_START:
            text_part: MessagePart = {"type": "text", "content": "", "runId": run_id}
            self._container_for(run_id).append(text_part)
            self._model_call_start[run_id] = text_part
            self._open_turn_parts[(run_id, "text")] = text_part
            return

        if event.event_type == EventType.TEXT_MESSAGE_CONTENT:
            part = self._open_turn_parts.get((run_id, "text"))
            if part is not None:
                part["content"] = part.get("content", "") + payload.get("delta", "")
            return

        if event.event_type == EventType.TEXT_MESSAGE_END:
            part = self._open_turn_parts.pop((run_id, "text"), None)
            if payload.get("discarded"):
                # The model call failed mid-stream, or a hook overruled the reply it ended with:
                # the user sees none of it. Its parts start at its text part, open or ended.
                self._open_turn_parts.pop((run_id, "reasoning"), None)
                start = self._model_call_start.pop(run_id, None)
                container = self._container_for(run_id)
                index = next((i for i, existing in enumerate(container) if existing is start), None)
                if index is not None:
                    del container[index:]
                return
            if part is not None:
                raw = part.get("content", "")
                if payload.get("joins_truncated"):
                    raw = self._detach_last_text(self._container_for(run_id), run_id) + raw
                    part["content"] = raw
                self._last_text[run_id] = (part, raw)
                if raw:
                    part["content"] = self._prenormalize_source_citations(raw)
            return

        if event.event_type == EventType.REASONING_MESSAGE_START:
            reasoning_part: MessagePart = {"type": "reasoning", "content": "", "runId": run_id}
            self._container_for(run_id).append(reasoning_part)
            self._open_turn_parts[(run_id, "reasoning")] = reasoning_part
            return

        if event.event_type == EventType.REASONING_MESSAGE_CONTENT:
            part = self._open_turn_parts.get((run_id, "reasoning"))
            if part is not None:
                part["content"] = part.get("content", "") + payload.get("delta", "")
            return

        if event.event_type == EventType.REASONING_MESSAGE_END:
            self._open_turn_parts.pop((run_id, "reasoning"), None)
            return

        # Everything else (STEP_STARTED/STEP_FINISHED, STATE_SNAPSHOT,
        # TOOL_UNAVAILABLE, legacy AGENT_START/AGENT_COMPLETE/TOOL_CALL/
        # TOOL_RESULT/TOOL_BLOCKED duplicates already handled via their
        # alias above) carries nothing new for the transcript.
