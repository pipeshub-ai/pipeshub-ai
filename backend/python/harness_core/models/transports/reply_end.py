"""Telling a streamed reply that was cut off from a whole one.

A provider ends a reply by saying why it stopped (``finish_reason``, ``stop_reason``). When the connection to it closes
in good order halfway, nothing raises, and that missing reason is the only sign. Some compatible servers and gateways
never send one, though, so a missing reason counts only for an endpoint that has given one with a text reply before, in
this process: a whole answer is never taken for a cut one because its server says less than others do.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harness_core.kernel.core.exceptions import TransportError
from harness_core.kernel.core.usage_source import MAIN_SOURCE, current_llm_usage_source

if TYPE_CHECKING:
    from harness_core.kernel.core.messages import AssistantMessage
    from harness_core.kernel.core.tool_schema import ToolChoice

# `TransportError.code` of a reply that stopped before its end.
ANSWER_CUT_OFF = "answer_cut_off"


class ReplyEnds:
    """The endpoints, by model and address (with the API route, where a server has more than one), that say why a text
    reply stopped."""

    def __init__(self) -> None:
        super().__init__()
        self._telling: set[tuple[str, str]] = set()

    def cut_off(self, model: str, address: str, *, ended: bool) -> bool:
        """Whether a text reply is cut off, given whether it came with the reason it ``ended``."""
        if ended:
            self._telling.add((model, address))
        return not ended and (model, address) in self._telling

    def clear(self) -> None:
        self._telling.clear()


REPLY_ENDS = ReplyEnds()


def reply_cut_off(context: str) -> TransportError:
    """The error of a reply whose stream closed halfway, classed as the dropped connection it is.

    An answer keeps the text its reader has seen and says that it was cut off. A sub-agent's reply is asked for again,
    as after any dropped connection: half of it would reach the parent agent as the whole."""
    error = TransportError(
        f"{context}: the stream closed before the reply ended",
        retryable=current_llm_usage_source() != MAIN_SOURCE,
        partial_output=True,
        code=ANSWER_CUT_OFF,
    )
    error.__cause__ = ConnectionError("the stream closed before the reply ended")
    return error


def check_reply_end(
    context: str, message: AssistantMessage, *, model: str | None, address: object, ended: bool,
    tool_choice: ToolChoice | None = None,
) -> None:
    """Raise when ``message``, just streamed by ``model`` at ``address``, was cut off.

    Left alone: a reply with tool calls, which some servers end without a reason; one with no text, which the agent
    asks for again; and the answer-only turn of a run past its limit (``tool_choice`` ``"none"``), whose answer already
    says it was cut short and would be lost to a fixed sentence."""
    if not model or message.tool_calls or not message.text.strip():
        return
    if REPLY_ENDS.cut_off(model, str(address or ""), ended=ended) and tool_choice != "none":
        raise reply_cut_off(context)


__all__ = ["ANSWER_CUT_OFF", "REPLY_ENDS", "ReplyEnds", "check_reply_end", "reply_cut_off"]
