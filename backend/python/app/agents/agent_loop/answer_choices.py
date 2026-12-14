"""Answer choices: a block of follow-up choices under a finished answer, offered by the deployment's extension.

An answer may end with a block of choices (``{id, label, options: [{id, recordId?}]}``) the person can pick from; picking
one asks for the same answer again with that choice applied. The block is ids only: the ``label`` is the text the
extension supplied, and an option names a record by id, never by title, so what a reader sees of an option is decided
when the message is read, for that reader.

Two rules keep a choice from doing anything the first answer did not:

* **Offered only after a read-only turn.** A turn that ran any tool that is not classified read-only (an MCP tool, an
  unclassified one, a write) offers no block. A tool is read-only only on positive evidence: its effect tag.
* **The re-answer is read-only.** The turn a pick starts (``AgentContext.answer_choice`` is set) refuses every call that
  is not classified read-only, so no side effect of the first answer can happen again.

The block never reaches the model: it is not part of the answer text, a tool row or the history sent to the model.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from app.agents.agent_loop.hooks._tool_naming import resolve_tool_name
from app.agents.agent_loop.hooks.flow_guard import is_loop_machinery
from harness_core.kernel.durable.effects import classify_tool_effect
from harness_core.kernel.hooks.events import HookEvent

if TYPE_CHECKING:
    from app.agent_loop_lib.hooks.middleware.context import ToolCallContext
    from app.agent_loop_lib.hooks.middleware.pipeline import Middleware, Next
    from harness_core.kernel.hooks.registry import HookRegistry

logger = logging.getLogger(__name__)

# The bounds of a block (Node holds the same ones when it stores it).
MAX_OPTIONS: Final = 8
MAX_ID_CHARS: Final = 128
MAX_BLOCK_ID_CHARS: Final = 64
MAX_LABEL_CHARS: Final = 200
# The label of a block whose options name a record, whatever the extension wrote: that text could quote a record's
# title. Node holds the same text.
RECORD_CHOICES_LABEL: Final = "Choose one to go on"

# How long the finished answer waits for the extension's block; the durable run's offer has the same limit.
OFFER_DEADLINE_S: Final = 5.0

# Request-state key: a turn ran a call that is not classified read-only.
_NON_READ_KEY: Final = "answer_choices_non_read"
# Request-state key: the guard below watched this request's calls (a request it did not watch cannot say it was read-only).
_WATCHED_KEY: Final = "answer_choices_watched"
READ_ONLY_REFUSAL: Final = (
    "This answer is being produced again with a different choice applied, so only read-only tools may run. "
    "The call was not made. Answer from what can be read."
)


@dataclass(frozen=True)
class AnswerChoiceOption:
    """One choice: its id, and the record it names (by id), if any."""

    id: str
    record_id: str | None = None


@dataclass(frozen=True)
class AnswerChoices:
    """A block of choices: its id, the label the extension supplied, and its options."""

    id: str
    label: str
    options: tuple[AnswerChoiceOption, ...]

    def to_wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "options": [
                {"id": o.id, **({"recordId": o.record_id} if o.record_id is not None else {})} for o in self.options
            ],
        }


@dataclass(frozen=True)
class ChosenAnswerChoice:
    """The pick that started a re-answer: the block, and the options picked with the record each names. The server
    resolved these from the block it saved; the client sent only ids."""

    block_id: str
    options: tuple[AnswerChoiceOption, ...]

    @property
    def option_ids(self) -> tuple[str, ...]:
        return tuple(o.id for o in self.options)


@dataclass(frozen=True)
class AnswerChoiceContext:
    """What the extension is told about a turn: the verified caller and conversation, the question, the pick that
    started this turn (None for a first answer) and the request's state (the same mapping the other extension hooks get)."""

    org_id: str
    user_id: str
    conversation_id: str
    question: str
    chosen: ChosenAnswerChoice | None
    state: Mapping[str, Any]


@dataclass(frozen=True)
class AnsweredTurn:
    """The finished turn: its answer text and the records its citations name."""

    answer: str
    cited_record_ids: tuple[str, ...] = ()


def _is_id(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit


def parse_answer_choices(raw: object) -> AnswerChoices | None:
    """A block from the extension's reply, or None when it does not hold up (every field is checked; nothing partial)."""
    if isinstance(raw, AnswerChoices):
        raw = raw.to_wire()
    if not isinstance(raw, Mapping):
        return None
    block_id, label, options = raw.get("id"), raw.get("label"), raw.get("options")
    if not _is_id(block_id, MAX_BLOCK_ID_CHARS) or not _is_id(label, MAX_LABEL_CHARS):
        return None
    if not isinstance(options, Sequence) or isinstance(options, str) or not 0 < len(options) <= MAX_OPTIONS:
        return None
    parsed: list[AnswerChoiceOption] = []
    for item in options:
        if not isinstance(item, Mapping) or not _is_id(item.get("id"), MAX_ID_CHARS):
            return None
        record_id = item.get("recordId")
        if record_id is not None and not _is_id(record_id, MAX_ID_CHARS):
            return None
        # Ids only: any other field of an option (a title, text) is not kept.
        parsed.append(AnswerChoiceOption(item["id"], record_id))
    if len({o.id for o in parsed}) != len(parsed):
        return None
    of_records = any(o.record_id is not None for o in parsed)
    return AnswerChoices(block_id, RECORD_CHOICES_LABEL if of_records else label, tuple(parsed))


def parse_chosen_answer_choice(raw: object) -> ChosenAnswerChoice | None:
    """The pick the server sent (``{blockId, options: [{id, recordId?}]}``), or None when absent or malformed."""
    if not isinstance(raw, Mapping):
        return None
    block_id, options = raw.get("blockId"), raw.get("options")
    if not _is_id(block_id, MAX_BLOCK_ID_CHARS) or not isinstance(options, list) or not 0 < len(options) <= MAX_OPTIONS:
        return None
    picked: list[AnswerChoiceOption] = []
    for item in options:
        if not isinstance(item, Mapping) or not _is_id(item.get("id"), MAX_ID_CHARS):
            return None
        record_id = item.get("recordId")
        if record_id is not None and not _is_id(record_id, MAX_ID_CHARS):
            return None
        picked.append(AnswerChoiceOption(item["id"], record_id))
    return ChosenAnswerChoice(str(block_id), tuple(picked))


def note_non_read_call(state: dict[str, Any]) -> None:
    """Record that the turn ran a call that is not classified read-only."""
    state[_NON_READ_KEY] = True


def turn_was_read_only(state: Mapping[str, Any]) -> bool:
    """True when no call of the turn was other than read-only."""
    return state.get(_NON_READ_KEY) is not True


def _has_effect(tool_path: str, tags: Any) -> bool:  # noqa: ANN401 - Iterable[Tag]
    """False for the loop's own machinery (planning, ending the run, tool disclosure): it has no effect of its own.
    Spawning a sub-agent is not exempt: what the child does is not seen here, so the turn is not read-only."""
    tags = list(tags)
    return not is_loop_machinery(tool_path, tags) or any(tag.key == "spawn" for tag in tags)


def calls_were_read_only(names: Iterable[str], registry: Any) -> bool:  # noqa: ANN401 - a ToolRegistry
    """True when every call a durable run made (by the name its model used) is classified read-only, from the run's own
    registry. A name the registry does not hold (an MCP tool built at its first use, a delegate, anything unlisted)
    is not read-only: only positive evidence counts, as in the guard above."""
    for name in names:
        path = registry.path_for_name(name)
        if path is None:
            return False
        tags = registry.tags_for_name(name)
        if _has_effect(path, tags) and classify_tool_effect(name, tags).effect != "read":
            return False
    return True


def answer_choice_guard(context: Any) -> Middleware[ToolCallContext]:  # noqa: ANN401 - the request's AgentContext
    """PRE_TOOL_USE: note every call that is not classified read-only (before it can run, so a call later refused
    still counts: fail closed), and in a re-answer refuse it. The loop's own machinery has no effect of its own: the
    calls it leads to are seen here themselves."""

    async def _middleware(ctx: ToolCallContext, next_fn: Next) -> None:
        if _has_effect(ctx.tool_path, ctx.tags):
            effect = classify_tool_effect(resolve_tool_name(ctx), ctx.tags)
            if effect.effect != "read":
                note_non_read_call(context.tool_state)
                if getattr(context, "answer_choice", None) is not None:
                    logger.info("answer_choices.refused_non_read_call")
                    ctx.deny(READ_ONLY_REFUSAL)
                    return
        await next_fn()

    return _middleware


def register_answer_choice_guard(hooks: HookRegistry, context: Any) -> None:  # noqa: ANN401
    """Adds the guard to today's loop. A request without it is never offered a block."""
    context.tool_state[_WATCHED_KEY] = True
    hooks.on(HookEvent.PRE_TOOL_USE).use(answer_choice_guard(context))  # pyright: ignore[reportUnknownMemberType, reportUnusedCallResult]


async def offer_answer_choices(
    context: Any,  # noqa: ANN401 - the request's AgentContext
    answer: str,
    cited_record_ids: Sequence[str] = (),
) -> dict[str, Any] | None:
    """The block to put under a finished answer, as it goes on the wire; None for no block.

    None when the turn ran a call that is not read-only, when it is itself a re-answer, or when the extension offers
    none, fails, or returns a block that does not hold up. ``CancelledError`` propagates."""
    # Imported here: the seam module imports this package's types lazily.
    from app import edition_services

    state = context.tool_state
    if state.get(_WATCHED_KEY) is not True or getattr(context, "answer_choice", None) is not None:
        return None
    if not turn_was_read_only(state):
        return None
    turn_context = AnswerChoiceContext(
        org_id=str(getattr(context, "org_id", "") or ""),
        user_id=str(getattr(context, "user_id", "") or ""),
        conversation_id=str(getattr(context, "conversation_id", "") or ""),
        question=str(state.get("query") or ""),
        chosen=None,
        state=state,
    )
    try:
        async with asyncio.timeout(OFFER_DEADLINE_S):
            offered = await edition_services.answer_choices(turn_context, AnsweredTurn(answer, tuple(cited_record_ids)))
    except Exception as exc:
        logger.warning("answer_choices.failed errorType=%s", type(exc).__name__)
        return None
    if offered is None:
        return None
    block = parse_answer_choices(offered)
    if block is None:
        logger.warning("answer_choices.invalid")
        return None
    return block.to_wire()
