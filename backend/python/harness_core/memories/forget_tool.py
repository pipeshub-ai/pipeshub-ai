"""``forget_memory`` (ADR-MEM-04): the person asks for a remembered note to be forgotten, and decides it on a card.

Every call is asked about (the host wraps its approval policy so that no rule lets one through unasked), and the
host forgets only on the person's own approval of exactly this call, which it re-reads in the run's journal: this
tool only names the approval it ran under. A forgotten memory is deleted as the Memories page deletes it, and its
fact buried: the same words proposed again wait for the person's review. The same fact in other words does not wait.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, override

from harness_core.effects.types import EffectKey, args_digest
from harness_core.interactions.hold import approval_interaction_id
from harness_core.memories.types import ForgetApproval, MemoryRefused, MemoryUnavailable
from harness_core.tools.base import ParameterType, Tag, Tool, ToolOutput, ToolParameter
from harness_core.tools.durable_port import current_tool_context
from harness_core.tools.tags import EFFECT_TAG_KEY, TAG_RISK_DESTRUCTIVE, TAG_SINK_SELF

if TYPE_CHECKING:
    from harness_core.memories.ports import MemorySource

FORGET_MEMORY_TOOL: Final = "forget_memory"
MAX_MEMORY_ID_CHARS: Final = 256

FORGOTTEN: Final = (
    "Forgotten: that note is deleted. The same thing may be saved again if it comes up later. Tell the user it is "
    "forgotten, and do not promise that it won't be remembered again."
)
GONE: Final = "That note was already gone; nothing more to forget. Tell the user it is forgotten."
NOT_ONE_OF_THEIRS: Final = (
    "That is not a remembered note of the user's that can be forgotten here (check the id from the remembered notes "
    "or recall_memories). Nothing was forgotten."
)
NOT_HERE: Final = "Remembered notes can't be changed in this conversation. Nothing was forgotten."
NOT_APPROVED: Final = (
    "Nothing was forgotten: the user's approval of this exact request could not be confirmed. They can delete it on "
    "their Memories page."
)
NOT_FORGOTTEN: Final = "Memory is unavailable right now, so nothing was forgotten. Tell the user to try again later."
UNKNOWN: Final = (
    "Memory did not answer, so it is not known whether the note was forgotten. Tell the user; asking again is safe "
    "(an already forgotten note answers that it is gone)."
)


def refused_text(refused: MemoryRefused) -> str:
    """What the model is told about a forget the host refused, by the host's code."""
    if refused.detail == "MEMORY_WRITE_NOT_GRANTED":
        return NOT_HERE
    if refused.detail == "MEMORY_FORGET_NOT_APPROVED":
        return NOT_APPROVED
    return NOT_ONE_OF_THEIRS


class ForgetMemoryTool(Tool):
    """``tool_id``: the id the run's approval policy and journal know this tool by (the host's namespace)."""

    def __init__(self, source: MemorySource, *, tool_id: str) -> None:
        self._source = source
        self._tool_id = tool_id

    @property
    def tool_id(self) -> str:
        return self._tool_id

    @property
    @override
    def name(self) -> str:
        return FORGET_MEMORY_TOOL

    @property
    @override
    def short_description(self) -> str:
        return "Forget one of the user's remembered notes, after they confirm it."

    @property
    @override
    def description(self) -> str:
        return (
            "Forget one remembered note when the user asks you to forget, delete or stop remembering something about "
            "them or this conversation. Give the id of the note (the id attribute in the remembered notes, or from "
            "recall_memories; look it up first if you were not given it). One note per call: for several, call it "
            "once for each. The user is asked to confirm every forget, so never call it to tidy up or on your own "
            "initiative, and never to correct a fact (use remember with replaces for that). Do not tell the user a "
            "note is forgotten until this tool says so."
        )

    @property
    @override
    def path(self) -> str:
        return f"/toolsets/memory/{FORGET_MEMORY_TOOL}"

    @property
    @override
    def tags(self) -> list[Tag]:
        # A write the host makes to the person's own store, never undone; forgetting a gone note is a no-op.
        return [Tag(EFFECT_TAG_KEY, "write"), TAG_SINK_SELF, TAG_RISK_DESTRUCTIVE, Tag("idempotent", "true")]

    @property
    @override
    def parameters(self) -> list[ToolParameter]:
        return [
            ToolParameter(
                name="memory_id",
                type=ParameterType.STRING,
                description="The id of the remembered note to forget.",
                required=True,
            )
        ]

    @override
    async def execute(self, **kwargs: Any) -> ToolOutput:
        memory_id = kwargs.get("memory_id")
        if not isinstance(memory_id, str) or not memory_id.strip() or len(memory_id) > MAX_MEMORY_ID_CHARS:
            return ToolOutput(success=False, error="`memory_id` must be a remembered note's id.", error_code="invalid_call")
        ctx = current_tool_context()
        if ctx is None:
            return ToolOutput(success=False, error=NOT_HERE, error_code="unavailable")
        if ctx.interaction_id is None:
            # Run unasked: the approval policy found it cannot succeed. Say why, not that nobody approved it.
            try:
                _ = await self._source.forgettable(memory_id)
            except MemoryRefused as refused:
                return ToolOutput(success=False, error=refused_text(refused), error_code="failed")
            except MemoryUnavailable:
                return ToolOutput(success=False, error=NOT_FORGOTTEN, error_code="unavailable")
        called = ctx.args_digest or args_digest(dict(kwargs))
        interaction = ctx.interaction_id or approval_interaction_id(EffectKey(ctx.run_id, self._tool_id, called))
        approval = ForgetApproval(interaction, called, ctx.called_as)
        try:
            forgotten = await self._source.forget_approved(memory_id, approval)
        except MemoryRefused as refused:
            return ToolOutput(success=False, error=refused_text(refused), error_code="failed")
        except MemoryUnavailable:
            # The request may have been made and its answer lost: the note may be forgotten or not.
            return ToolOutput(success=False, error=UNKNOWN, error_code="unavailable")
        return ToolOutput(success=True, data={"memoryId": memory_id, "result": FORGOTTEN if forgotten else GONE})


__all__ = ["FORGET_MEMORY_TOOL", "ForgetMemoryTool", "refused_text"]
