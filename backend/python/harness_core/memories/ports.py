"""The port a run reaches governed memory through (P7.3)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harness_core.memories.types import (
        MemoryProposal,
        ProposedMemory,
        RecalledMemory,
    )


class MemorySource(Protocol):
    """One run's view of memory, bound to that run by the host (its token, its pin).

    ``recall`` answers what the run's admission pinned that is still there, in
    the pinned order; ``propose`` keeps a memory the run's model asked to
    remember until the run ends (idempotent for the same proposal). Raises
    ``MemoryRefused`` for a proposal the host refuses and ``MemoryUnavailable``
    when the host cannot be reached.
    """

    async def recall(self) -> Sequence[RecalledMemory]: ...

    async def propose(self, proposal: MemoryProposal) -> ProposedMemory: ...

    async def search(self, query: str) -> Sequence[RecalledMemory]:
        """The memories the run could be given that ``query`` matches, best first (ADR-MEM-03 D3), each with its label;
        the host applies recall's gates as they are now. Raises ``MemoryUnavailable`` when it cannot search."""
        ...

    async def turn_proposals(self) -> Sequence[RecalledMemory]:
        """What this turn has proposed so far, from any of its runs (a hand-off's engine child included): a later pass
        is shown them as known and drops an exact repeat (ADR-MEM-02). Raises ``MemoryUnavailable``."""
        ...


__all__ = ["MemorySource"]
