"""Mid-run input for a classic chat turn: a question sent while the answer streams is read by the
agent loop before its next model call, and the answer goes on.

The inbox lives in the process that runs the turn. A steer that reaches another worker finds no
inbox and answers `not_active`; the client then keeps the question in its queue, which sends it
after the answer, as it always has.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

from app.agents.agent_loop.cancellation.policy import may_cancel

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.agents.agent_loop.cancellation.registry import RunOwner

__all__ = ["MAX_STEERED_PER_RUN", "STEER_REGISTRY", "SteerInbox", "SteerOutcome", "SteerRegistry", "SteeredInput"]

# The client's queue holds five; a run takes no more than that.
MAX_STEERED_PER_RUN = 5

SteerOutcome = Literal["accepted", "not_active", "forbidden", "full"]


@dataclass(frozen=True)
class SteeredInput:
    id: str
    text: str
    # Its number among the questions this run read, given when it is read: the saved transcript and the live timeline
    # key the question by it.
    seq: int = 0


@dataclass
class SteerInbox:
    """What the user sent to one running turn, in order, until the loop reads it."""

    owner: RunOwner
    _waiting: list[SteeredInput] = field(default_factory=list)
    read_ids: list[str] = field(default_factory=list)
    closed: bool = False
    # Tells the client and the server which questions the loop read: the client keeps the rest in its queue, the
    # server stores these in the conversation, in the order they were read.
    announce: Callable[[list[SteeredInput]], Awaitable[None]] | None = None

    def put(self, item: SteeredInput) -> bool:
        if self.closed or len(self._waiting) + len(self.read_ids) >= MAX_STEERED_PER_RUN:
            return False
        self._waiting.append(item)
        return True

    async def drain(self) -> list[SteeredInput]:
        taken, self._waiting = self._waiting, []
        taken = [replace(item, seq=len(self.read_ids) + n) for n, item in enumerate(taken, 1)]
        if taken:
            self.read_ids.extend(item.id for item in taken)
            if self.announce is not None:
                await self.announce(taken)
        return taken


class SteerRegistry:
    """Run id to inbox, for this process. Single event loop, no await between read and write: no lock."""

    def __init__(self) -> None:
        self._inboxes: dict[str, SteerInbox] = {}

    def register(self, run_id: str, owner: RunOwner) -> SteerInbox:
        inbox = SteerInbox(owner=owner)
        self._inboxes[run_id] = inbox
        return inbox

    def get(self, run_id: str) -> SteerInbox | None:
        return self._inboxes.get(run_id)

    def unregister(self, run_id: str) -> None:
        inbox = self._inboxes.pop(run_id, None)
        if inbox is not None:
            inbox.closed = True

    def steer(self, run_id: str, requester: RunOwner, item: SteeredInput) -> SteerOutcome:
        inbox = self._inboxes.get(run_id)
        if inbox is None or inbox.closed:
            return "not_active"
        if not may_cancel(inbox.owner, requester):
            return "forbidden"
        return "accepted" if inbox.put(item) else "full"


STEER_REGISTRY = SteerRegistry()
