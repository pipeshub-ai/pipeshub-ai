"""Memory that could not be checked for a run: the host could not read the org's memory policy or the person's switch.

That is never "nothing remembered". The pre-run step tells the model, and the memory tools answer ``incomplete`` with
the reason ``check_unavailable``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, NoReturn

from harness_core.memories.types import MemoryUnavailable

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic import JsonValue

    from harness_core.memories.types import (
        ForgetApproval,
        MemoryProposal,
        MemoryScope,
        ProposedMemory,
        RecalledMemory,
    )

UNAVAILABLE_NOTE: Final = (
    "Memory note: what you remember about this user could not be checked for this run, so no remembered notes are "
    "given. Do not assume you know nothing about them; if it matters, tell the user you could not check what they "
    "told you before."
)


def check_unavailable(note: str) -> dict[str, JsonValue]:
    """A memory tool's answer when memory could not be checked: ``incomplete``, never "nothing found". New each call."""
    return {"outcome": "incomplete", "reasons": ["check_unavailable"], "items": [], "note": note}


class MemoryUncheckedAtAdmission(MemoryUnavailable):
    """Memory could not be checked when the run was admitted: the host already told the person."""


class UnavailableMemorySource:
    """The memory of a run admitted while memory could not be checked: every call is unavailable, for the whole run."""

    @staticmethod
    def _unavailable() -> NoReturn:
        raise MemoryUncheckedAtAdmission("memory could not be checked when the run was admitted")

    async def recall(self) -> Sequence[RecalledMemory]:
        self._unavailable()

    async def known(self) -> Sequence[RecalledMemory]:
        self._unavailable()

    async def propose(self, proposal: MemoryProposal) -> ProposedMemory:
        self._unavailable()

    async def search(self, query: str) -> Sequence[RecalledMemory]:
        self._unavailable()

    async def turn_proposals(self) -> Sequence[RecalledMemory]:
        self._unavailable()

    async def forgettable(self, memory_id: str) -> MemoryScope:
        self._unavailable()

    async def forget_approved(self, memory_id: str, approval: ForgetApproval) -> bool:
        self._unavailable()


__all__ = ["UNAVAILABLE_NOTE", "MemoryUncheckedAtAdmission", "UnavailableMemorySource", "check_unavailable"]
