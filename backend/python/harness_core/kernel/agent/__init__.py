# pyright: basic
from __future__ import annotations

import asyncio
import datetime
import logging
from typing import TYPE_CHECKING, Any

from harness_core.context.results import result_batch
from harness_core.contracts.canonical_json import canonical_digest
from harness_core.kernel.agent import hook_dispatch as hooks
from harness_core.kernel.agent import observability as obs
from harness_core.kernel.agent import resume as agent_resume
from harness_core.kernel.agent import streaming as agent_streaming
from harness_core.kernel.agent.loops import StepOutcome
from harness_core.kernel.agent.prompt import build_system_blocks, build_system_prompt
from harness_core.kernel.agent.tool_loop import (
    PENDING_APPROVAL,
    ToolCallOutcome,
    compute_duplicate_flags,
    execute_tool_call,
    tool_schemas_for_turn,
)
from harness_core.kernel.budget.pricing import get_context_window
from harness_core.kernel.context.base import ContextBudget
from harness_core.kernel.context.errors import ContextError
from harness_core.kernel.core.context import RunContext
from harness_core.kernel.core.exceptions import (
    AgentError,
    BudgetStop,
    HookBlocked,
    RunCancelled,
    TransportError,
)
from harness_core.kernel.core.messages import (
    AssistantMessage,
    ToolMessage,
    UserMessage,
    add_loop_note,
    dedupe_tool_call_ids,
)
from harness_core.kernel.core.responses import RunUsage, StopReason
from harness_core.kernel.core.scope import RunScope, TurnScope
from harness_core.kernel.core.stall import RoundCall, StallState, next_stall, stalled
from harness_core.kernel.core.streaming import (
    StreamCompleteEvent,
    TextDeltaEvent,
    ThinkingDeltaEvent,
    ToolCallDeltaEvent,
    in_pieces,
)
from harness_core.kernel.core.tokens import (
    count_message_tokens,
    count_schema_tokens,
    count_text_tokens,
)
from harness_core.kernel.core.tool_content import content_to_json, tool_message_content
from harness_core.kernel.core.turn_limit import (
    CutShort,
    cut_short_note,
    next_stale_rounds,
    step_footer,
)
from harness_core.kernel.core.types import (
    AgentResult,
    AgentTurn,
    Artifact,
    Confidence,
    Goal,
    Message,
    MessageRole,
    Todo,
    ToolCall,
    ToolResult,
)
from harness_core.kernel.events import AgentEvent, EventType
from harness_core.kernel.hooks.builtin.turn_guards import install_turn_guards
from harness_core.log_lines import failure_reason, log_failure, provider_code
from harness_core.models.transports.base import llm_error_class
from harness_core.tools.executor import ToolExecutor, log_tool_call_end
from harness_core.tools.tags import TAG_LIFECYCLE_TERMINAL, TAG_SPAWN_BATCH

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from harness_core.kernel.agent.spec import AgentSpec
    from harness_core.kernel.context.manager import ContextManager
    from harness_core.kernel.core.responses import ModelResponse
    from harness_core.kernel.runtime import AgentRuntime
    from harness_core.models.base import Model

logger = logging.getLogger(__name__)

# Each retry after partial output re-streams the answer from the start, so a
# connection that keeps dropping mid-answer is not retried indefinitely.
_MAX_RETRIES_AFTER_PARTIAL_OUTPUT = 2


_content_to_json = content_to_json
_tool_result_content_to_message_content = tool_message_content


class Agent:
    """The fundamental agent: an `AgentSpec` (system prompt + tools + model
    + loop shape) bound to an `AgentRuntime` (shared services). Never
    subclassed — every behavioral difference between agents is a different
    `AgentSpec`/`AgentRuntime` combination, built by an `AgentFactory`,
    `AgentBuilder`, or by hand.

    `run(goal)` resolves the transport, then hands the entire turn loop to
    `spec.loop` (a `LoopStrategy`) — see `agent/loops.py`. Loop strategies
    drive the run by calling `step()` (this class's one, fixed,
    hook-instrumented turn primitive: PRE_TURN -> context shaping -> guarded
    model call -> tool dispatch -> POST_TURN) as many times as their shape
    needs, plus the small set of composition primitives below
    (`inject_user_message`, `last_tool_result`, `succeed`/`fail`) — nothing
    about `step()` itself changes per loop shape, which is what lets new
    loops (see `examples/`) be added with zero changes to this file.
    """

    def __init__(
        self, spec: "AgentSpec", runtime: "AgentRuntime", *,
        session_id: str | None = None, run_id: str | None = None,
    ) -> None:
        self._spec = spec
        self._runtime = runtime
        self._session_id = session_id

        # The Model is resolved lazily on first run() call, from
        # `spec.model.resolve(runtime.transport_registry)`, so that the
        # registry factory is not invoked at construction time. `Agent`
        # depends on the `Model` abstraction (Dependency Inversion) — never
        # on a concrete `LLMTransport` — so a differently-implemented
        # `Model` (a retry/cache/fallback decorator) can be substituted
        # without touching this class.
        self._model: "Model | None" = None
        # Cumulative usage across every LLM call this run has made so far —
        # the source of truth for callers that used to read
        # `agent.transport.total_input_tokens` off a concrete transport.
        self._usage = RunUsage()

        # ToolExecutor is always constructed — even with no `tool_registry`
        # configured (falls back to an empty one) — because special routes
        # (spawn_agent, clarify, best_of_n, replan, handoff, ...) dispatch
        # via `override_execute` and never need a real tool resolved, only
        # the PreToolUse/PostToolUse pipelines around them. Shares the
        # RUNTIME's single HookRegistry kernel, never a private one, so
        # PRE_TOOL_USE/POST_TOOL_USE middleware sees every tool call from
        # every agent sharing this runtime — including children spawned via
        # `AgentRuntime.run_child()`.
        self._executor = ToolExecutor(
            runtime.tool_registry,  # pyright: ignore[reportArgumentType]
            runtime.hooks,
            opik_enabled=runtime.opik_enabled,
            opik_project_name=runtime.opik_project_name,
            invocation_journal=runtime.invocation_journal,
        )
        self._hooks = self._executor.kernel

        # Deterministic per-turn guards every agent needs regardless of role
        # (budget/cancellation/deadline-warning/truncation-recovery) —
        # dispatched through the SAME kernel as PRE_TOOL_USE/POST_TOOL_USE,
        # idempotent per kernel instance (see hooks/middleware/builtin/
        # turn_guards.py). The confidence-gate/stall-detection guards are
        # deliberately NOT installed here — see that module's docstring —
        # opt in per role via `spec.middleware` below instead.
        install_turn_guards(
            self._hooks,
            budget=runtime.budget,
            cancellation_token=runtime.cancellation_token,
        )
        # Per-spec deterministic middleware (see AgentSpec.middleware's
        # docstring) — e.g. `require_critique()` bundled with a specific
        # agent definition regardless of which runtime ends up hosting it.
        for install in spec.middleware:
            install(self._hooks)

        # `run_id`, when given (a caller-supplied id — e.g. a streaming
        # client's `runId` — that must match every frame this run emits), overrides
        # `RunContext.run_id`'s own `default_factory` uuid4 rather than
        # generating one and mapping between the two afterward.
        self._run_ctx = RunContext(
            role_name=spec.name, model=spec.model.model,
            **({"run_id": run_id} if run_id else {}),  # pyright: ignore[reportArgumentType]
        )

        # Run-scoped conversation state — created fresh in run() unless a
        # caller (AgentRuntime.run_child, resume()) pre-seeds it.
        self._context = None

        # The per-`run()` ambient-state container (see `core/scope.py`) —
        # `None` until `run()` actually starts (this Agent may never have
        # run yet, or may be a throwaway instance `run_child()` is about to
        # configure). Everything that used to be a separate `Agent._xyz`
        # mutable field (`_todos`, `_visible_tools`, `_extra_prompt_
        # sections`, `_turns`, `_resume_turn_index`) now lives on this one
        # object instead — see the property forwarding below, which keeps
        # every existing `agent.todos`/`agent.visible_tools`/... call site
        # working unchanged. Deliberately NOT reset to `None` after `run()`
        # returns, so callers can still read `agent.todos`/`agent.run_ctx`/
        # etc. off a completed run (existing behavior).
        self._scope: RunScope | None = None
        # One-shot inheritance source: `AgentRuntime.run_child()` stashes
        # the spawning parent's `RunScope` here BEFORE calling `run()`; the
        # first `run()` call consumes and clears it (see `_inherit_from`).
        self._parent_scope: RunScope | None = None

        self._streaming: bool = False
        self._event_emitter_override = None
        self.last_stream_result: AgentResult | None = None
        # Consecutive turns where all tool results were empty or errors —
        # appended to tool-result footers so the model can make a reactive
        # stop decision (see the step footer block in step()).
        self._stale_tool_rounds: int = 0
        # Stall and runaway-loop detection across those rounds (BU-06): past its bound the run answers instead.
        self._stall: StallState = StallState()

        # Async subagents: spawn_agent(detach=true) fires the child as a
        # fire-and-forget background task; tracked here purely to hold a
        # strong reference (asyncio only weakly retains scheduled tasks).
        self._detached_tasks: set = set()

        # Parallel batch spawns: when a turn has multiple spawn_agent calls,
        # step() pre-launches every one of them as a concurrent asyncio Task
        # here, keyed by ToolCall.id, BEFORE any of them reach
        # SpawnAgentTool.handle() — the handler just awaits its own slot.
        self._pending_spawn_tasks: dict[str, asyncio.Task] = {}

    # ---- AgentHandle surface (see tools/special_route.py) ----

    @property
    def spec(self) -> "AgentSpec":
        return self._spec

    @property
    def runtime(self) -> "AgentRuntime":
        return self._runtime

    @property
    def run_ctx(self) -> RunContext:
        return self._run_ctx

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def todos(self) -> list[Todo]:
        return self._scope.todos if self._scope is not None else []

    @todos.setter
    def todos(self, value: list[Todo]) -> None:
        if self._scope is not None:
            self._scope.todos = value

    @property
    def visible_tools(self) -> set[str] | None:
        return self._scope.visible_tools if self._scope is not None else None

    @visible_tools.setter
    def visible_tools(self, value: set[str] | None) -> None:
        if self._scope is not None:
            self._scope.visible_tools = value

    @property
    def context(self) -> "ContextManager | None":
        """This Agent's conversation `ContextManager` — `None` before the
        first `run()` call unless a caller pre-seeded it via
        `seed_context()`. Read-only surface for code that needs to append
        to or read the live conversation (e.g. `LoopStrategy` implementations
        injecting synthetic tool results) without reaching into `_context`
        directly."""
        return self._context

    def seed_context(self, context: "ContextManager") -> None:
        """Pre-seed this Agent's conversation context BEFORE calling
        `run()` — the documented extension point for callers that need
        `run()` to start from existing conversation history (e.g. previous
        turns reloaded from persistence) instead of the empty
        `ContextManager` `run()` creates on its own the first time
        `self._context is None`. `AgentRuntime.run_child()` and `resume()`
        use this same seam internally."""
        self._context = context

    @property
    def streaming(self) -> bool:
        """Whether this Agent is currently emitting per-token
        `TEXT_MESSAGE_*`/`REASONING_MESSAGE_*` deltas in addition to its
        normal lifecycle/tool events — true while driven via `Agent.
        stream()`, or when a caller opts a plain `run()` into the same
        behavior (e.g. `AgentRuntime.run_child(..., mirror_events=True)`,
        so a sub-agent's own turns fan into the SAME shared emitter the
        parent's events already flow through)."""
        return self._streaming

    @streaming.setter
    def streaming(self, value: bool) -> None:
        self._streaming = value

    @property
    def scope(self) -> RunScope | None:
        """This run's `RunScope`, once `run()` has started — `None` before
        the first `run()` call. Exposed (beyond the individual `todos`/
        `visible_tools`/... forwarding properties below) so callers that
        already hold a live `Agent` reference (e.g. `run_child()` callers
        wanting to pass `parent_scope=`) don't have to reach through a
        `ToolScope`/`TurnScope` chain that may not exist for them."""
        return self._scope

    @property
    def event_emitter(self):
        return self._event_emitter_override or self._runtime.event_emitter

    @property
    def model(self) -> "Model | None":
        """The resolved `Model` for this agent's `spec.model.provider` —
        `None` until the first `run()`/`run_from_message()` call resolves
        it lazily."""
        return self._model

    @property
    def usage(self) -> RunUsage:
        """Cumulative token usage across every LLM call this run has made
        so far — the source of truth for callers (e.g. the CLI) that used
        to read cumulative counters off a concrete transport instance."""
        return self._usage

    @property
    def started_at(self) -> str | None:
        return self._scope.started_at if self._scope is not None else None

    @property
    def max_turns(self) -> int:
        return self._spec.max_turns

    @property
    def start_turn_index(self) -> int:
        """Which turn index a `LoopStrategy` should start iterating from —
        0 for a fresh run, or the checkpoint's next turn after `resume()`."""
        return self._scope.resume_turn_index if self._scope is not None else 0

    def extract_text(self, msg: Message) -> str:
        """Plain text of `msg` — `AssistantMessage.text` (TextPart content
        only; thinking is deliberately excluded from user-facing output,
        same as the transports that parse it) for assistant messages, the
        raw string content for every other role."""
        if isinstance(msg, AssistantMessage):
            return msg.text
        if isinstance(msg.content, str):
            return msg.content
        return ""

    async def emit(self, event_type: EventType, payload: dict) -> None:
        emitter = self.event_emitter
        if emitter is None:
            return
        event = AgentEvent(event_type=event_type, run_context=self._run_ctx, payload=payload)
        await emitter.emit(event)

        # Events a surface derives from this one (see
        # `AgentRuntime.derive_events`) follow it on the same emitter.
        derive = self._runtime.derive_events
        if derive is not None:
            for derived in derive(event):
                await emitter.emit(derived)

    async def _discard_streamed_attempt(self, turn_index: int, reasoning_open: bool) -> bool:
        """Close a model call that raised mid-stream with `discarded: True`,
        or take back one whose reply a POST_MODEL hook overruled after it
        ended (`ModelResponseContext.discard_text`).

        The user never sees what it streamed: a failed call is not in the
        conversation history and may be retried, an overruled reply is
        replaced by the next turn. So consumers drop this call's text and
        reasoning rather than leave a fragment on screen, or show it twice.
        Returns whether every consumer was told."""
        discarded = {"turn_index": turn_index, "discarded": True}
        try:
            if reasoning_open:
                await self.emit(EventType.REASONING_MESSAGE_END, discarded)
            await self.emit(EventType.TEXT_MESSAGE_END, discarded)
        except Exception:
            # The model call's own error, or the run itself, is what the caller must see.
            logger.warning("Could not discard the model call's streamed output", exc_info=True)
            return False
        return True

    # ---- composition primitives for LoopStrategy implementations ----

    async def inject_user_message(self, text: str, *, pinned: bool = False) -> None:
        """Append a USER message to this run's conversation — how a
        `LoopStrategy` steers the model between `step()` calls (a plan, a
        phase transition, a self-critique nudge) without reaching into
        context internals.

        `pinned=True` additionally exempts this message from
        `shape_sliding_window`'s eviction — for the rare injected message
        whose loss would break the loop's own control flow (a plan the
        rest of the run executes against), not just degrade guidance. See
        `UserMessage.pinned`."""
        await self._context.add(UserMessage(content=text, injected=True, pinned=pinned))  # pyright: ignore[reportOptionalMemberAccess]

    def set_prompt_section(self, name: str, content: str | None) -> None:
        """Add/replace/remove one run-scoped system-prompt section (see
        `agent/prompt.py`). Prefer `inject_user_message` for steering the
        model turn-to-turn; this is for the rarer case of changing what the
        model is TOLD IT IS, not what it's being asked to do next."""
        if self._scope is None:
            return
        if content:
            self._scope.extra_prompt_sections[name] = content
        else:
            self._scope.extra_prompt_sections.pop(name, None)

    def _cut_off_reply_parts(self) -> list[str]:
        """Texts of the text-only replies cut off at the output-token limit
        that end this run's turns so far, oldest first. The model was asked
        to continue each one, so they and the next reply form one answer."""
        turns = self._scope.turns if self._scope is not None else []
        parts: list[str] = []
        for turn in reversed(turns):
            msg = turn.messages[-1] if turn.messages else None
            if turn.tool_calls or not isinstance(msg, AssistantMessage) or not msg.truncated:
                break
            parts.append(msg.text)
        parts.reverse()
        return parts

    def last_reply_cut(self) -> bool:
        """Whether this run's last reply was cut off and never continued to its end."""
        return bool(self._cut_off_reply_parts())

    def last_assistant_text(self) -> str:
        """Text of the most recent assistant message across this run's
        turns so far, or "" if none. A reply cut off at the output-token
        limit is returned whole, joined with its continuations."""
        cut_off = "".join(self._cut_off_reply_parts())
        if cut_off:
            return cut_off
        turns = self._scope.turns if self._scope is not None else []
        for turn in reversed(turns):
            for msg in reversed(turn.messages):
                if msg.role == MessageRole.ASSISTANT:
                    text = self.extract_text(msg)
                    if text:
                        return text
        return ""

    def last_tool_result(self, name: str) -> Any:
        """The `.content` of the most recent result for a tool named `name`
        across this run's turns so far, or `None` if it hasn't been called
        yet. Lets a `LoopStrategy` react to e.g. `critique_plan`'s verdict
        without parsing the raw turn/message structure itself."""
        turns = self._scope.turns if self._scope is not None else []
        for turn in reversed(turns):
            for tr in reversed(turn.tool_results):
                if tr.name == name:
                    return tr.content
        return None

    def has_successful_tool_result(self, name: str) -> bool:
        """Whether the most recent turn that contained a result for tool
        `name` has at least one NON-ERROR result for it. Lets a
        `LoopStrategy` distinguish "all spawn_agent calls errored" (retry)
        from "at least one spawn ran" (proceed to verify)."""
        turns = self._scope.turns if self._scope is not None else []
        for turn in reversed(turns):
            results = [tr for tr in turn.tool_results if tr.name == name]
            if results:
                return any(not tr.is_error for tr in results)
        return False

    async def succeed(
        self,
        goal: Goal,
        output: Any,
        artifacts: list[Artifact] | None = None,
        *,
        event: str = "agent_complete",
        summary: str = "",
        detail: dict | None = None,
        confidence: Confidence | None = None,
        record_ids: list[str] | None = None,
        needs_input: str | None = None,
    ) -> AgentResult:
        """Build and persist a successful `AgentResult` from this run's
        recorded turns. The one, shared tail for every "run finished
        successfully" exit — used by `Agent.step()` itself (no-tool-calls
        exit, `task_complete` exit) and directly by loop strategies that
        want to end the run on their own terms (e.g. `SingleShotLoop`).

        `confidence`/`record_ids`/`needs_input` are the optional typed
        sub-agent output contract (see `AgentResult`, `core/types.py`) —
        `None`/`[]` when the terminal tool call didn't set them, same as
        every other caller of this method before this contract existed."""
        turns = self._scope.turns if self._scope is not None else []
        result = AgentResult(
            goal=goal, output=output, artifacts=artifacts or [], turns=list(turns),
            success=True, usage=self._usage,
            confidence=confidence, record_ids=record_ids or [], needs_input=needs_input,
            end_event=event,
        )
        await self.emit(EventType.AGENT_COMPLETE, {"output": output if not isinstance(output, str) else output[:200]})
        await obs.write_state(self, goal, "completed", turn_index=len(turns), started_at=self.started_at or _now())
        await obs.append_timeline(self, event, summary, "completed", detail or {})
        messages = await self._context.messages() if self._context else []
        await obs.save_checkpoint(self, "agent_complete", goal, messages, len(turns))
        await self._post_agent(result)
        return result

    async def fail(
        self,
        goal: Goal,
        error: str,
        *,
        event: str = "agent_failed",
        summary: str | None = None,
        detail: dict | None = None,
        status: str = "failed",
        error_class: str | None = None,
        error_detail: str | None = None,
        error_code: str | None = None,
    ) -> AgentResult:
        """Build and persist a failed `AgentResult` — the shared tail for
        every "run stopped without succeeding" exit (blocked hooks,
        cancellation, transport errors, max_turns exhausted).

        `error` reaches frames, the timeline, traces and a parent agent, so it
        never holds a provider's text; `error_detail` does (see `AgentResult`)."""
        turns = self._scope.turns if self._scope is not None else []
        result = AgentResult(
            goal=goal, turns=list(turns), success=False, error=error, usage=self._usage,
            cancelled=(status == "cancelled"), end_event=event, error_class=error_class, error_code=error_code,
        ).with_error_detail(error_detail)
        await self.emit(
            EventType.CANCELLATION if status == "cancelled" else EventType.ERROR,
            {"error": error},
        )
        await obs.write_state(self, goal, status, turn_index=len(turns), started_at=self.started_at or _now())
        await obs.append_timeline(self, event, summary or error, status, detail or {"error": error})
        await self._post_agent(result)
        return result

    async def _post_agent(self, result: AgentResult) -> None:
        await hooks.dispatch_post_agent(self._hooks, result, scope=self._scope)

    # ---- run ----

    async def run_from_message(self, message: str) -> AgentResult:
        """Top-level entry from a raw user message: parse intent -> build a
        structured Goal -> check feasibility -> run(). A thin composition
        over `run()`, not a second Agent — the structured Goal's
        requirements/success_criteria/constraints already render into the
        system prompt's goal-brief section (see `agent/prompt.py`)."""
        from harness_core.kernel.agent.feasibility import FeasibilityChecker
        from harness_core.kernel.agent.goal import GoalBuilder
        from harness_core.kernel.agent.intent import IntentParser
        from harness_core.kernel.agent.single_shot_runner import (
            build_task_complete_runtime,
        )

        if self._model is None:
            self._resolve_model()

        auxiliary_runtime = build_task_complete_runtime(
            self._runtime.transport_registry,  # pyright: ignore[reportArgumentType]
            opik_enabled=self._runtime.opik_enabled,
            opik_project_name=self._runtime.opik_project_name,
        )
        intent = await IntentParser(auxiliary_runtime, self._spec.model).parse(message)
        goal = await GoalBuilder(auxiliary_runtime, self._spec.model).build(intent)
        await FeasibilityChecker(self._runtime.tool_registry).check(goal)
        return await self.run(goal)

    def _resolve_model(self) -> None:
        if self._runtime.transport_registry is None:
            raise AgentError("No transport configured. Set AgentRuntime.transport_registry.")
        self._model = self._spec.model.resolve(self._runtime.transport_registry)

    async def run(
        self,
        goal: Goal,
        *,
        _resume_turn_index: int = 0,
        _resume_started_at: str | None = None,
        _resume_todos: list[Todo] | None = None,
        _resume_extensions: dict[str, Any] | None = None,
        _skip_start: bool = False,
        _skip_user_message: bool = False,
    ) -> AgentResult:
        """`_skip_user_message`: the goal's question is already in the history (a request that
        continues a turn stopped on a tool call), so the run starts as usual but adds no new user
        message for it. `_skip_start` also skips the start events and PRE_AGENT."""
        if self._model is None:
            self._resolve_model()
        if self._context is None:
            from harness_core.kernel.context.manager import ContextManager
            self._context = ContextManager()

        self._scope = RunScope(
            identity=self._run_ctx, spec=self._spec, runtime=self._runtime, goal=goal,
            session_id=self._session_id, resume_turn_index=_resume_turn_index,
            todos=list(_resume_todos) if _resume_todos is not None else [],
        )
        # One-shot: a parent scope stashed by `run_child()` is consumed on
        # the FIRST `run()` call only (re-running the same Agent instance,
        # e.g. across a resume, must not re-inherit).
        if self._parent_scope is not None:
            self._scope._inherit_from(self._parent_scope)
            self._parent_scope = None
        if _resume_extensions:
            from harness_core.kernel.core.scope import known_persisted_slots
            self._scope.restore_extensions(_resume_extensions, known_persisted_slots())

        # Opik trace for this run (see transport/opik_tracing.py) — a no-op
        # context manager unless tracing is enabled AND this is a ROOT run
        # (no parent_run_id); every LLM-call span made anywhere during the
        # `with` block, including by sub-agents awaited inline below, nests
        # under this one trace automatically via Opik's own context storage.
        from harness_core.models.transports.opik_tracing import maybe_start_run_trace

        with maybe_start_run_trace(
            enabled=self._runtime.opik_enabled, run_ctx=self._run_ctx,
            goal=goal, project_name=self._runtime.opik_project_name,
        ) as trace:
            if _skip_start:
                self._scope.started_at = _resume_started_at or _now()
            else:
                await self.emit(EventType.AGENT_START, {"goal": goal.description})
                self._scope.started_at = _now()
                await obs.write_state(self, goal, "starting", turn_index=0, started_at=self.started_at)  # pyright: ignore[reportArgumentType]
                await obs.append_timeline(self, "agent_start", f"Agent started: {goal.description[:80]}", "starting", {"goal": goal.description})

                try:
                    await hooks.dispatch_pre_agent(self._hooks, goal, scope=self._scope)
                except HookBlocked as e:
                    result = AgentResult(
                        goal=goal, turns=[], success=False, error=f"Blocked before start: {e}", end_event="agent_blocked",
                    )
                    await obs.write_state(self, goal, "failed", turn_index=0, started_at=self.started_at)  # pyright: ignore[reportArgumentType]
                    await obs.append_timeline(self, "agent_blocked", f"pre_agent hook blocked run: {e}", "failed", {"error": str(e)})
                    await self._post_agent(result)
                    return result

                if not _skip_user_message:
                    await self._context.add(UserMessage(content=goal.request_text()))

            result = await self._spec.loop.run(self, goal)
            try:
                trace.output = {  # pyright: ignore[reportOptionalMemberAccess]
                    "success": result.success,
                    "output": str(result.output) if result.output is not None else None,
                    "error": result.error,
                    "turns": len(result.turns),
                }
            except Exception:
                pass
            return result

    # ---- the step primitive ----

    async def step(
        self, goal: Goal, turn_index: int, *, final_answer_only: bool = False, cut_short: CutShort = "turns"
    ) -> StepOutcome:
        """One turn: PRE_TURN guards -> context shaping -> guarded model
        call -> tool dispatch -> POST_TURN. The one fixed unit every
        `LoopStrategy` calls, any number of times, in any order. Hooks
        dispatched here apply identically no matter which loop is driving —
        this is what keeps deterministic control (budget, cancellation,
        guardrails, truncation recovery) middleware-owned regardless of
        loop shape.

        `final_answer_only=True` is the wrap-up turn after `max_turns` (see
        `loops.py::_finish_after_max_turns`): the call asks for no tool calls
        (`tool_choice="none"`), only calls to tools that end the run are
        executed (see `_drop_non_terminal_tool_calls`), and the reply's text
        is the answer only if it made no other call. The request for that
        answer rides on the latest tool result's loop footer, this call's
        copy only (see `add_loop_note`). A failed model call
        or a reply with no answer returns `continue` instead of failing the
        run, so the caller can fall back to what it already has.
        """
        spec, runtime, context = self._spec, self._runtime, self._context

        # Per-turn ambient state (see `core/scope.py`) — created once here
        # and threaded through every hook dispatch and tool call this turn
        # makes, so middleware can reach `ctx.scope.turn.run...` uniformly
        # regardless of which event fired.
        turn_scope = TurnScope(run=self._scope, turn_index=turn_index)
        # Created before anything is spawned this turn, so children inherit the same holder.
        approval_holder = self._scope.get(PENDING_APPROVAL)

        if not final_answer_only and stalled(getattr(self, "_stall", StallState())):
            # The rounds so far made no progress (BU-06): answer from what was gathered, flagged, as a limit does.
            from harness_core.kernel.agent.loops import finish_cut_short

            return StepOutcome("stop", result=await finish_cut_short(self, goal, "stall", turn_index=turn_index))
        try:
            await hooks.dispatch_pre_turn(self._hooks, turn_index, scope=turn_scope, final_answer=final_answer_only)
        except BudgetStop:
            # The budget refused another working turn (BUDGETEND): answer from what was gathered, flagged.
            from harness_core.kernel.agent.loops import finish_cut_short

            return StepOutcome("stop", result=await finish_cut_short(self, goal, "budget", turn_index=turn_index))
        except RunCancelled as e:
            return StepOutcome("stop", result=await self.fail(
                goal, str(e), event="agent_cancelled", summary="Agent cancelled", status="cancelled",
                detail={"turn_index": turn_index},
            ))
        except HookBlocked as e:
            return StepOutcome("stop", result=await self.fail(
                goal, f"Blocked before turn {turn_index}: {e}", event="turn_blocked",
                summary=f"pre_turn hook blocked turn {turn_index}: {e}",
            ))

        await self.emit(EventType.TURN_START, {"turn_index": turn_index})
        await obs.write_state(self, goal, "calling_llm", turn_index=turn_index, started_at=self.started_at)  # pyright: ignore[reportArgumentType]
        await obs.append_timeline(self, "llm_call", f"Calling LLM (turn {turn_index})", "calling_llm", {"turn_index": turn_index})

        # A question sent while the run goes on is read here, ahead of the next model call. Not on the
        # first turn (nothing has run yet) nor the wrap-up one (no turn follows it to answer).
        if runtime.steer_inbox is not None and turn_index > 0 and not final_answer_only:
            for steered in await runtime.steer_inbox.drain():
                # Framed, or a model that reads it as the newest request drops the task it was doing.
                note = f"While you were working, the user sent another message:\n{steered.text}\n\nReply to it, and still finish their earlier request."
                await context.add(UserMessage(content=note))  # pyright: ignore[reportOptionalMemberAccess]

        messages = await context.messages()  # pyright: ignore[reportOptionalMemberAccess]

        tool_schemas = tool_schemas_for_turn(self, spec, runtime)
        # Stable and volatile blocks when the builder splits them, so the
        # transport can end a cache breakpoint on the stable one; `system` is
        # their join, for transports that take one string.
        system_blocks = build_system_blocks(
            spec, runtime, goal, self._scope.todos, self._scope.extra_prompt_sections,
        )
        system_prompt = (
            "\n\n".join(block for block in system_blocks if block) if system_blocks
            else build_system_prompt(spec, runtime, goal, self._scope.todos, self._scope.extra_prompt_sections)
        )

        # --- Context shaping (pre_model hooks): the Phase-1 context-
        # engineering pipeline (budget reduction -> tool-result clearing ->
        # offload -> sliding window -> auto-compact) over what's about to be
        # sent, plus the deterministic deadline-warning guard. Stored
        # history in `context` is untouched — shaping is per-call. The
        # system prompt and tool schemas go on the same call, so the messages
        # get only what they leave of the window; no shaper changes either.
        budget = ContextBudget.for_model(
            spec.model.model, context_window=spec.model.context_window,
            reserved_prompt_tokens=count_text_tokens(system_prompt or "") + count_schema_tokens(tool_schemas),
            reserved_output_tokens=spec.model.reserved_output_tokens,
        )
        try:
            messages = await hooks.dispatch_pre_model(
                self._hooks, messages, budget, turn_index=turn_index, max_turns=spec.max_turns, scope=turn_scope,
            )
        except ContextError as e:
            # The shaped request would be rejected by the provider (or lose the
            # question), so this turn makes no model call. On the wrap-up turn
            # the caller falls back to what the run already has.
            if final_answer_only:
                await obs.append_timeline(
                    self, "final_answer_turn_failed", f"Context could not be shaped: {e}",
                    "calling_llm", {"turn_index": turn_index, "error": str(e)},
                )
                return StepOutcome("continue")
            return StepOutcome("stop", result=await self.fail(
                goal, f"Context could not be shaped: {e}", event="context_budget_exceeded",
                summary=f"Context could not be shaped: {e}",
            ))
        if final_answer_only:
            carried_before = len(messages)
            final_note = cut_short_note(cut_short)
            if add_loop_note(messages, final_note) != "step_footer":
                # No tool result to hang the footer on. `add_loop_note`'s
                # fallback is an injected user message, which is the shape
                # its own docstring warns about: an instruction posing as the
                # user after tool output reads as a prompt attack and Azure
                # rejects the request. A SystemMessage here is worse --
                # Anthropic's Messages API refuses `role: system` among the
                # messages. The system prompt is the one channel every
                # transport accepts, so the note goes there instead.
                del messages[carried_before:]
                if system_blocks:
                    system_blocks = [*system_blocks, final_note]
                system_prompt = (
                    f"{system_prompt}\n\n{final_note}" if system_prompt
                    else final_note
                )

        cut_off_parts = self._cut_off_reply_parts()

        llm_kwargs: dict = {}
        if final_answer_only:
            # Not tools=None: providers reject tool-call history without the
            # definitions, and the unchanged list keeps the cached prefix.
            llm_kwargs["tool_choice"] = "none"
        if spec.model.thinking_budget is not None:
            llm_kwargs["thinking_budget"] = spec.model.thinking_budget
        if spec.model.effort is not None:
            llm_kwargs["effort"] = spec.model.effort

        failures_after_partial_output = 0

        async def _call_llm() -> "ModelResponse":
            nonlocal failures_after_partial_output
            if not self._streaming:
                return await self._model.complete(  # pyright: ignore[reportOptionalMemberAccess]
                    messages=messages, tools=tool_schemas or None, system=system_prompt,
                    model=spec.model.model,
                    **({"system_blocks": system_blocks} if system_blocks else {}),
                    **llm_kwargs,
                )

            # --- Streaming branch: consume the StreamEvent stream, firing
            # per-token TEXT_MESSAGE_* events for text deltas, terminating on exactly
            # one StreamCompleteEvent carrying the full ModelResponse.
            text_start: dict = {"turn_index": turn_index}
            if cut_off_parts:
                # Tentative: lets the live answer keep the cut-off text on
                # screen, but this turn may still turn out to call a tool.
                text_start["continues_truncated"] = True
            await self.emit(EventType.TEXT_MESSAGE_START, text_start)
            final_response: "ModelResponse | None" = None
            # Reasoning brackets its own message, lazily opened on the
            # first `ThinkingDeltaEvent` (not every turn reasons) and
            # closed the moment text starts — reasoning always precedes
            # text within a turn (provider behavior) — or at turn end for
            # a reasoning-then-tool-call turn with no text at all.
            reasoning_open = False
            # final_answer live streaming: one extractor per tool-call index,
            # keyed by ToolCallDeltaEvent.index. Only final_answer calls
            # stream; other tool calls feed nothing.
            from harness_core.kernel.core.json_stream import AnswerArgumentStreams

            _answer_streams = AnswerArgumentStreams(runtime.streamed_answer_argument)
            # Composing a long non-final_answer call (a code block, an image
            # prompt) emits nothing for its whole duration because the deltas
            # are dropped below and TEXT_MESSAGE_END only fires once the stream
            # ends. Any narration preceding it has already cleared the client's
            # status line, so re-assert "still working" once, on the first delta.
            tool_args_state_sent = False
            try:
                async for event in in_pieces(self._model.stream(  # pyright: ignore[reportOptionalMemberAccess]
                    messages=messages, tools=tool_schemas or None, system=system_prompt,
                    model=spec.model.model,
                    **({"system_blocks": system_blocks} if system_blocks else {}),
                    **llm_kwargs,
                ), runtime.piece_interval_s):
                    if isinstance(event, ThinkingDeltaEvent):
                        if not reasoning_open:
                            await self.emit(EventType.REASONING_MESSAGE_START, {"turn_index": turn_index})
                            reasoning_open = True
                        await self.emit(EventType.REASONING_MESSAGE_CONTENT, {"delta": event.delta})
                    elif isinstance(event, TextDeltaEvent):
                        if reasoning_open:
                            await self.emit(EventType.REASONING_MESSAGE_END, {"turn_index": turn_index})
                            reasoning_open = False
                        await self.emit(EventType.TEXT_MESSAGE_CONTENT, {"delta": event.delta})
                    elif isinstance(event, ToolCallDeltaEvent):
                        # Route argument deltas of an answer-delivering tool (see
                        # `AgentRuntime.streamed_answer_argument`) into
                        # TEXT_MESSAGE_CONTENT so answer consumers receive them
                        # unchanged. For all other tools the delta is intentionally
                        # dropped here — the fully assembled call from
                        # StreamCompleteEvent is what matters.
                        decoded = _answer_streams.feed(event)
                        if decoded is not None:
                            if decoded:
                                if reasoning_open:
                                    await self.emit(EventType.REASONING_MESSAGE_END, {"turn_index": turn_index})
                                    reasoning_open = False
                                await self.emit(EventType.TEXT_MESSAGE_CONTENT, {"delta": decoded})
                        elif not tool_args_state_sent:
                            tool_args_state_sent = True
                            await obs.write_state(
                                self, goal, "calling_llm", turn_index=turn_index, started_at=self.started_at,  # pyright: ignore[reportArgumentType]
                            )
                    elif isinstance(event, StreamCompleteEvent):
                        final_response = event.response
            except Exception as exc:
                discarded = await self._discard_streamed_attempt(turn_index, reasoning_open)
                if isinstance(exc, TransportError) and exc.partial_output:
                    failures_after_partial_output += 1
                    if discarded and failures_after_partial_output <= _MAX_RETRIES_AFTER_PARTIAL_OUTPUT:
                        exc.discard_partial_output()
                    logger.warning(
                        "Model stream failed after partial output (turn %d, failure %d, retryable=%s): %s",
                        turn_index, failures_after_partial_output, exc.retryable, exc,
                    )
                raise
            if reasoning_open:
                await self.emit(EventType.REASONING_MESSAGE_END, {"turn_index": turn_index})
            text_end: dict = {"turn_index": turn_index}
            if (
                cut_off_parts and final_response is not None
                and not self._extract_tool_calls(final_response.message)
            ):
                # Confirmed: this turn's text continues the cut-off reply, so
                # the saved transcript joins them into one part.
                text_end["joins_truncated"] = True
            await self.emit(EventType.TEXT_MESSAGE_END, text_end)
            if final_response is None:
                raise AgentError("Model.stream() completed without a StreamCompleteEvent")
            return final_response

        # --- Guarded, hook-wrapped LLM call. Parallel guardrails: input
        # guardrails race the LLM call itself via `_guarded_call`
        # instead of running serially before it.
        try:
            response = await _guarded_call(
                hooks.dispatch_guardrail_input(self._hooks, messages, scope=turn_scope),
                hooks.call_model_wrapped(self._hooks, _call_llm),
            )
        except HookBlocked as e:
            return StepOutcome("stop", result=await self.fail(
                goal, f"Guardrail blocked: {e}", event="guardrail_blocked",
                summary=f"Input guardrail blocked turn {turn_index}: {e}",
            ))
        except Exception as e:
            cls = llm_error_class(e)
            log_failure(logger, "llm_call.failed", e, error_class=cls, turn=turn_index)
            reason = failure_reason(e, cls)
            if final_answer_only:
                await obs.append_timeline(
                    self, "final_answer_turn_failed", f"Final-answer LLM call failed: {reason}",
                    "calling_llm", {"turn_index": turn_index, "error": reason},
                )
                return StepOutcome("continue")
            return StepOutcome("stop", result=await self.fail(
                goal, f"LLM call failed: {reason}", event="llm_call_failed", summary=f"LLM call failed: {reason}",
                error_class=cls, error_detail=f"LLM call failed: {e}", error_code=provider_code(e),
            ))

        response_msg = response.message
        dropped_calls = False
        if final_answer_only:
            kept = await self._drop_non_terminal_tool_calls(response_msg, turn_index)
            dropped_calls = kept is not response_msg
            response_msg = kept
        self._usage.add(response.usage)
        if runtime.budget is not None:
            await runtime.budget.record_turn(
                response.usage.input_tokens, response.usage.output_tokens,
                response.usage.cache_read_tokens, response.usage.cache_write_tokens,
                # The model this agent asked for: a sub-agent on its own model shares its parent's budget.
                model=spec.model.model or None,
                cache_write_1h_tokens=response.usage.cache_write_1h_tokens,
            )

        if isinstance(response_msg, AssistantMessage) and response_msg.tool_calls:
            history_ids = {
                call.id
                for msg in await context.messages()  # pyright: ignore[reportOptionalMemberAccess]
                if isinstance(msg, AssistantMessage)
                for call in msg.tool_calls or ()
            }
            renamed = dedupe_tool_call_ids([response_msg], history_ids)
            if renamed:
                logger.info(
                    "agent %s turn %d: renamed %d of %d tool call id(s) that were empty or already in the conversation",
                    self.spec.name, turn_index, renamed, len(response_msg.tool_calls),
                )
        await context.add(response_msg)  # pyright: ignore[reportOptionalMemberAccess]

        if response.stop_reason == StopReason.CANCELLED:
            # Stop Generation (Phase 3b): the transport's `stream()` saw
            # `runtime.cancellation_token` fire mid-response and returned
            # early — `response_msg` (just added to context above) already
            # carries whatever text streamed before that, with any
            # in-progress tool call dropped (see `LangChainTransport.
            # stream()`). Route to the SAME `status="cancelled"` outcome
            # the PRE_TURN `check_not_cancelled` guard produces, so
            # `AnswerFinalizer` has one cancelled-branch contract to
            # handle regardless of which check caught it.
            return StepOutcome("stop", result=await self.fail(
                goal, "Cancelled", event="agent_cancelled",
                summary=f"Agent cancelled mid-response (turn {turn_index})",
                status="cancelled", detail={"turn_index": turn_index},
            ))

        tool_calls = self._extract_tool_calls(response_msg)

        post_model_ctx = await hooks.dispatch_post_model(self._hooks, response_msg, tool_calls, turn_index, scope=turn_scope)
        if response_msg.truncated:
            await obs.append_timeline(
                self, "response_truncated",
                f"LLM response truncated at max output tokens (turn {turn_index})",
                "calling_llm", {"turn_index": turn_index, "had_tool_calls": bool(tool_calls)},
            )
            if tool_calls:
                trunc_results = post_model_ctx.recovery_tool_results or []
                for tr in trunc_results:
                    await context.add(ToolMessage(  # pyright: ignore[reportOptionalMemberAccess]
                        content=_tool_result_content_to_message_content(tr.content),
                        tool_call_id=tr.tool_call_id,
                    ))
                turn = AgentTurn(messages=[response_msg], tool_calls=tool_calls, tool_results=trunc_results)
            else:
                if post_model_ctx.recovery_message is not None:
                    await context.add(post_model_ctx.recovery_message)  # pyright: ignore[reportOptionalMemberAccess]
                turn = AgentTurn(messages=[response_msg], tool_calls=[], tool_results=[])
            self._scope.turns.append(turn)  # pyright: ignore[reportOptionalMemberAccess]
            await self.emit(EventType.TURN_COMPLETE, {"turn_index": turn_index})
            return StepOutcome("continue", turn=turn)

        if not tool_calls:
            # A POST_MODEL hook can veto "no tool calls -> done" by setting
            # `recovery_message` even on a non-truncated response — e.g. a
            # completion gate that requires an artifact-producing tool call
            # before accepting a text-only answer (see
            # `app/agents/agent_loop/hooks/completion_gate.py`), or a nudge
            # for an empty/whitespace-only response. Same shape as the
            # truncated branch above: inject the message and `continue`
            # instead of treating this as a successful terminal turn. Not on the
            # answer-only turn: no turn follows it that could answer the nudge.
            if post_model_ctx.recovery_message is not None and not final_answer_only:
                # On the last turn nothing replaces the reply: it stays, as the run's answer.
                if post_model_ctx.discard_text and self._streaming and turn_index + 1 < self.max_turns:
                    await self._discard_streamed_attempt(turn_index, reasoning_open=False)
                await context.add(post_model_ctx.recovery_message)  # pyright: ignore[reportOptionalMemberAccess]
                turn = AgentTurn(messages=[response_msg], tool_calls=[], tool_results=[])
                self._scope.turns.append(turn)  # pyright: ignore[reportOptionalMemberAccess]
                await self.emit(EventType.TURN_COMPLETE, {"turn_index": turn_index})
                return StepOutcome("continue", turn=turn)

            # Joined as-is: the model resumes exactly where it was cut off,
            # often mid-word, so any separator would corrupt the text.
            output = "".join(cut_off_parts) + self.extract_text(response_msg)
            # Text written before a call it was told not to make is narration
            # ("I'll check …"), not an answer.
            if final_answer_only and (dropped_calls or not output.strip()):
                return StepOutcome("continue")
            try:
                await hooks.dispatch_guardrail_output(self._hooks, output or "", scope=turn_scope)
            except HookBlocked as e:
                return StepOutcome("stop", result=await self.fail(
                    goal, f"Output guardrail blocked: {e}", event="guardrail_blocked",
                    summary=f"Output guardrail blocked: {e}",
                ))
            # Deliberately NOT appended to `self._scope.turns`: a plain terminal
            # text response (no tool calls) has never counted as a "turn"
            # in `AgentResult.turns` — only turns that actually dispatched
            # tool calls do. `terminal_turn` exists solely so
            # `write_turn_memory` has something to record.
            terminal_turn = AgentTurn(messages=[response_msg], tool_calls=[], tool_results=[])
            result = await self.succeed(
                goal, output, [],
                # The wrap-up answer after max_turns: the run still hit its cap.
                event="agent_complete_after_max_turns" if final_answer_only else "agent_complete",
                summary=f"Agent completed after {turn_index + 1} turn(s)",
                detail={"output": output[:200] if output else ""},
            )
            await obs.write_turn_memory(self, terminal_turn, turn_index)
            return StepOutcome("stop", result=result)

        # --- Process tool calls ---
        turn = AgentTurn(messages=[response_msg], tool_calls=tool_calls)
        tool_results: list[ToolResult] = []
        task_done = False
        final_output: object = None
        turn_artifacts: list[Artifact] = []
        final_confidence: Confidence | None = None
        final_record_ids: list[str] = []
        final_needs_input: str | None = None

        seen_tool_calls = turn_scope.seen_tool_calls

        # Pre-launch every NON-detached spawn_agent call this turn (one or
        # many) as a concurrent, dependency-aware asyncio Task via
        # `spawn_scheduler` — a call with `depends_on` waits for its
        # prerequisite(s) and gets their result folded into its goal
        # before it actually spawns; calls with no dependency on each
        # other still run fully in parallel. See `agent/spawn_scheduler.py`
        # for why this replaced a plain "pre-launch every call, no
        # ordering" batch.
        #
        # `detach=true` calls are deliberately excluded here: they launch
        # their OWN child exactly once, from inside `SpawnAgentTool.
        # handle()` (see `tools/builtin/coordination/spawn_agent.py::
        # _run_detached_spawn`), tracked via `self._detached_tasks` instead
        # of `_pending_spawn_tasks`. Pre-launching them here too used to
        # cause a genuine double-spawn: this batch would launch a child via
        # `schedule_spawn_batch`, then `handle()` would launch a SECOND,
        # entirely separate child for the same call and never await (or
        # even reference) the first one — an orphaned task silently
        # mutating shared runtime state after the turn moved on, at 2x the
        # cost.
        spawn_calls = [
            c for c in tool_calls
            if TAG_SPAWN_BATCH in runtime.tool_registry.tags_for_name(c.name)  # pyright: ignore[reportOptionalMemberAccess]
            and not c.arguments.get("detach")
        ]
        self._pending_spawn_tasks = {}
        spawn_scheduler = runtime.spawn_scheduler
        if spawn_calls and spawn_scheduler is not None:
            self._pending_spawn_tasks = await spawn_scheduler.schedule(
                self, runtime, spawn_calls, self._scope,
                goal=goal, turn_index=turn_index, started_at=self.started_at,
            )

        # --- Parallel non-spawn tool execution: every non-spawn call this
        # turn is independent by construction and runs concurrently.
        pre_call_messages = await context.messages()  # pyright: ignore[reportOptionalMemberAccess]

        async def _run_one_tool_call(call: ToolCall, *, is_duplicate: bool) -> ToolCallOutcome:
            if runtime.cancellation_token is not None and runtime.cancellation_token.is_cancelled:
                log_tool_call_end(
                    outcome="skipped", reason="cancelled_before_execution", error_class="cancelled",
                    tool=call.name, tool_call_id=call.id,
                )
                return ToolCallOutcome(result=ToolResult(
                    tool_call_id=call.id, name=call.name,
                    content="Cancelled before execution", is_error=True,
                ))
            return await execute_tool_call(
                self, call, spec, runtime, goal, pre_call_messages, turn_index,
                self.started_at, is_duplicate, response_msg, turn_scope,  # pyright: ignore[reportArgumentType]
            )

        # Everything from here through the spawn-await loop below can raise
        # (a parallel tool call, a checkpoint write, a POST_TURN hook) AFTER
        # `schedule_spawn_batch` above has already launched real
        # `asyncio.Task`s for this turn's spawn_agent calls. Those tasks run
        # independently of this method's control flow — an exception here
        # does not stop them. Without this `finally`, a failure anywhere in
        # this block would leave them running orphaned: still executing
        # child agents, still mutating shared runtime/hook/tool_state, long
        # after `Agent.step()` itself has failed out from under them. See
        # `spawn_scheduler.cancel_pending_spawn_tasks` — a no-op for tasks
        # this method already awaited to completion on the success path,
        # so running it unconditionally is safe.
        try:
            outcomes_by_id: dict[str, ToolCallOutcome] = {}
            # Every TAG_SPAWN_BATCH call (detached or not) is handled below,
            # sequentially, never in this gather — a non-detached one is
            # just awaiting its already-running `_pending_spawn_tasks`
            # slot, and a detached one only needs to fire its background
            # task, so serializing them here costs nothing and keeps the
            # two spawn code paths (pre-launched batch vs. detach)
            # entirely out of the plain-tool concurrency below.
            parallel_calls = [
                c for c in tool_calls
                if TAG_SPAWN_BATCH not in runtime.tool_registry.tags_for_name(c.name)  # pyright: ignore[reportOptionalMemberAccess]
            ]
            # Computed synchronously, in full, BEFORE any call in this wave
            # starts its own coroutine — see `compute_duplicate_flags()` for
            # why the check-then-add can't safely happen inside each call's
            # own (interleavable) coroutine.
            duplicate_flags = compute_duplicate_flags(parallel_calls, seen_tool_calls, runtime.tool_registry)  # pyright: ignore[reportArgumentType]
            if parallel_calls:
                window = spec.model.context_window or get_context_window(spec.model.model)
                with result_batch(len(tool_calls), window, call_tokens=count_message_tokens(response_msg)):
                    results = await asyncio.gather(
                        *(_run_one_tool_call(c, is_duplicate=duplicate_flags[c.id]) for c in parallel_calls)
                    )
                outcomes_by_id.update(zip((c.id for c in parallel_calls), results))
            for c in tool_calls:
                if TAG_SPAWN_BATCH in runtime.tool_registry.tags_for_name(c.name):  # pyright: ignore[reportOptionalMemberAccess]
                    outcomes_by_id[c.id] = await _run_one_tool_call(c, is_duplicate=False)

            for call in tool_calls:
                outcome = outcomes_by_id[call.id]
                tool_results.append(outcome.result)
                if outcome.task_done:
                    task_done = True
                    final_output = outcome.final_output
                    turn_artifacts.extend(outcome.artifacts)
                    final_confidence = outcome.confidence
                    final_record_ids = outcome.record_ids
                    final_needs_input = outcome.needs_input
            # A sub-agent left a call waiting for a person: this run waits for the answer too.
            pending = approval_holder.pending
            if not task_done and pending is not None and pending.end_turn:
                task_done = True
                final_output = pending.message

            # Step footer — observable loop-control state appended to every
            # tool result so the model can make a reactive stop decision
            # rather than relying on a stateful "two consecutive empty turns"
            # prose rule.  See _OPERATING_RULES in prompt_builder.py.
            self._stale_tool_rounds = next_stale_rounds(
                getattr(self, "_stale_tool_rounds", 0),
                [(tr.is_error, tr.content) for tr in tool_results],
            )
            arguments = {c.id: c.arguments for c in tool_calls}
            self._stall = next_stall(
                getattr(self, "_stall", StallState()),
                [
                    RoundCall(
                        tr.name,
                        canonical_digest(arguments.get(tr.tool_call_id, {})),
                        tr.is_error,
                        tr.content,
                    )
                    for tr in tool_results
                ],
            )
            footer = step_footer(turn_index, spec.max_turns, self._stale_tool_rounds)
            for tr in tool_results:
                message_content = _tool_result_content_to_message_content(tr.content)
                # Skip the footer on terminal-tool results — they stop the loop.
                is_terminal = TAG_LIFECYCLE_TERMINAL in runtime.tool_registry.tags_for_name(tr.name)  # pyright: ignore[reportOptionalMemberAccess]
                await context.add(ToolMessage(  # pyright: ignore[reportOptionalMemberAccess]
                    content=message_content,
                    step_footer=("" if is_terminal else footer),
                    tool_call_id=tr.tool_call_id,
                    is_error=tr.is_error,
                    artifact_meta=tr.artifact_meta,
                ))

            turn.tool_results = tool_results
            self._scope.turns.append(turn)  # pyright: ignore[reportOptionalMemberAccess]

            await obs.save_checkpoint(self, "post_tool", goal, await context.messages(), turn_index)  # pyright: ignore[reportOptionalMemberAccess]
            await hooks.dispatch_post_turn(self._hooks, turn_index, turn, scope=turn_scope)
            await obs.write_turn_memory(self, turn, turn_index)
            await self.emit(EventType.TURN_COMPLETE, {"turn_index": turn_index})
        finally:
            if spawn_scheduler is not None:
                await spawn_scheduler.cancel_pending(self._pending_spawn_tasks)

        if task_done:
            result = await self.succeed(
                goal, final_output, turn_artifacts,
                event="task_complete",
                summary="Task completed via task_complete tool",
                detail={"output": str(final_output)[:200]},
                confidence=final_confidence,
                record_ids=final_record_ids,
                needs_input=final_needs_input,
            )
            return StepOutcome("stop", result=result)

        return StepOutcome("continue", turn=turn)

    # ---- helpers ----

    def _extract_tool_calls(self, msg: Message) -> list[ToolCall]:
        """`ToolCall`s live on `AssistantMessage.tool_calls` directly now —
        no more scanning `content` blocks for a `TOOL_USE` type tag."""
        if isinstance(msg, AssistantMessage) and msg.tool_calls:
            return list(msg.tool_calls)
        return []

    async def _drop_non_terminal_tool_calls(self, msg: Message, turn_index: int) -> Message:
        """The final-answer turn still sends the tool list (providers reject
        tool history without tool definitions), and a provider that cannot
        take `tool_choice="none"` may call a tool anyway. Only calls that end
        the run (`TAG_LIFECYCLE_TERMINAL`, e.g. `final_answer`,
        `task_complete`) are kept. The rest are removed before the reply is
        recorded, so history never holds a call without a result; the text
        beside them is not taken as the answer (see `step`)."""
        registry = self._runtime.tool_registry
        kept: list[ToolCall] = []
        dropped: list[ToolCall] = []
        for call in self._extract_tool_calls(msg):
            terminal = registry is not None and TAG_LIFECYCLE_TERMINAL in registry.tags_for_name(call.name)
            (kept if terminal else dropped).append(call)
        if not dropped:
            return msg
        await obs.append_timeline(
            self, "final_answer_turn_tool_calls_ignored",
            f"Final-answer turn requested {len(dropped)} tool call(s); not executed",
            "calling_llm",
            {"turn_index": turn_index, "tools": [c.name for c in dropped]},
        )
        return msg.model_copy(update={"tool_calls": kept or None})

    def stream(self, goal: Goal, **run_kwargs):
        """Streaming turn loop: run this goal while yielding `AgentEvent`s
        as they occur instead of only returning the final `AgentResult`.
        The final `AgentResult` is available as `self.last_stream_result`
        once the generator is exhausted."""
        return agent_streaming.stream(self, goal, **run_kwargs)

    def stream_resume(
        self,
        thread_id: str,
        hil_responses: dict[str, str] | None = None,
    ):
        """Resume a durable thread while yielding the normal event stream."""
        return agent_streaming.resume_stream(
            self, thread_id, hil_responses=hil_responses
        )

    async def resume(self, checkpoint_id: str, hil_responses: dict[str, str] | None = None) -> "AgentResult":
        """Resume execution from a saved checkpoint. See `agent/resume.py`."""
        return await agent_resume.resume(self, checkpoint_id, hil_responses=hil_responses)

    async def resume_thread(self, thread_id: str, hil_responses: dict[str, str] | None = None) -> "AgentResult":
        """Resume the latest checkpoint for a thread/run identity. See `agent/resume.py`."""
        return await agent_resume.resume_thread(self, thread_id, hil_responses=hil_responses)

    async def rollback(
        self, thread_id: str, turn_index: int, hil_responses: dict[str, str] | None = None,
    ) -> "AgentResult":
        """Time-travel to a prior checkpoint, continuing as a new branch. See `agent/resume.py`."""
        return await agent_resume.rollback(self, thread_id, turn_index, hil_responses=hil_responses)


async def _guarded_call[T](guard: Coroutine[Any, Any, object], call: Coroutine[Any, Any, T]) -> T:
    """``call`` raced by its input guardrails. The first to fail cancels the other, a guardrail's failure
    winning a tie; cancelling the caller cancels both, so a provider call never runs on unobserved."""
    guarding: asyncio.Task[object] | None = None
    try:
        async with asyncio.TaskGroup() as group:
            guarding = group.create_task(guard)
            calling = group.create_task(call)
    except BaseExceptionGroup as failed:
        blocked = guarding.exception() if guarding is not None and guarding.done() and not guarding.cancelled() else None
        error = blocked or failed.exceptions[0]
        # Its own cause stays (a provider's SDK error under a TransportError is what says why it failed); only the
        # task group is left out of the chain.
        raise error from error.__cause__
    return calling.result()


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()
