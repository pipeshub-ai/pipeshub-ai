"""The port a run reaches governed memory through (P7.3)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harness_core.memories.types import (
        ForgetApproval,
        MemoryProposal,
        MemoryScope,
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

    async def known(self) -> Sequence[RecalledMemory]:
        """What the run's pin names that the person still has, never served: ``recall``'s answer with any memory a
        waiting correction withdraws kept in, for an after-turn pass not to propose again. Raises ``MemoryUnavailable``."""
        ...

    async def propose(self, proposal: MemoryProposal) -> ProposedMemory: ...

    async def search(self, query: str) -> Sequence[RecalledMemory]:
        """The memories the run could be given that ``query`` matches, best first (ADR-MEM-03 D3), each with its label;
        the host applies recall's gates as they are now. Raises ``MemoryUnavailable`` when it cannot search."""
        ...

    async def turn_proposals(self) -> Sequence[RecalledMemory]:
        """What this turn has proposed so far, from any of its runs (a hand-off's engine child included): a later pass
        is shown them as known and drops an exact repeat (ADR-MEM-02). Raises ``MemoryUnavailable``."""
        ...

    async def forgettable(self, memory_id: str) -> MemoryScope:
        """Whether the run may ask its person to forget ``memory_id`` (ADR-MEM-04 D1): the memory's scope when it may.
        Raises ``MemoryRefused`` (``MEMORY_NOT_FOUND``: not one this run may forget; ``MEMORY_WRITE_NOT_GRANTED``: the
        run may not change memories) and ``MemoryUnavailable``."""
        ...

    async def forget_approved(self, memory_id: str, approval: ForgetApproval) -> bool:
        """Forgets ``memory_id`` on the person's ``approval`` of exactly this call (ADR-MEM-04 D3); the host re-reads the
        decision. True: forgotten. False: it was already gone. Raises ``MemoryRefused``
        (``MEMORY_FORGET_NOT_APPROVED`` among others) and ``MemoryUnavailable``."""
        ...


__all__ = ["MemorySource"]
