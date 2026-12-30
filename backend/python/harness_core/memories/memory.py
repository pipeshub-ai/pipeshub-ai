"""The reference ``MemorySource``: one run's pinned memories and its proposals, in process."""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Final

from harness_core.contracts.generated.policy_data import RELEASE_DEFAULTS
from harness_core.effects.types import args_digest
from harness_core.memories.types import (
    MEMORY_KINDS,
    MEMORY_SCOPES,
    ForgetApproval,
    MemoryProposal,
    MemoryRefused,
    MemoryScope,
    MemoryUnavailable,
    ProposedMemory,
    RecalledMemory,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

MAX_PROPOSALS_PER_RUN = 10
MAX_SEARCHED_MEMORIES = 10
MAX_MEMORY_CHARS: Final = RELEASE_DEFAULTS.memory.max_chars


class InMemoryMemorySource:
    """Refuses what a host refuses: a scope the run was not granted, invalid content, the per-run cap."""

    def __init__(
        self,
        recalled: Iterable[RecalledMemory] = (),
        *,
        write_scopes: Iterable[MemoryScope] = (),
        run_id: str = "run",
        findable: Iterable[RecalledMemory] = (),
    ) -> None:
        self._recalled = list(recalled)
        # What a search may find beyond what was given (ADR-MEM-03 D3): the host's other allowed memories.
        self._findable = list(findable)
        self._scopes = frozenset(write_scopes)
        self._run_id = run_id
        self.proposed: dict[str, MemoryProposal] = {}
        self.down = False
        # ADR-MEM-04: the forgets a person approved, as (interaction, call digest), and what was forgotten.
        self.approved: set[tuple[str, str]] = set()
        self.forgotten: list[str] = []

    def forget(self, memory_id: str) -> None:
        """A memory deleted after admission is no longer served."""
        self._recalled = [m for m in self._recalled if m.memory_id != memory_id]
        self._findable = [m for m in self._findable if m.memory_id != memory_id]

    async def recall(self) -> Sequence[RecalledMemory]:
        if self.down:
            raise MemoryUnavailable("memory store unavailable")
        return list(self._recalled)

    async def known(self) -> Sequence[RecalledMemory]:
        return await self.recall()

    async def search(self, query: str) -> Sequence[RecalledMemory]:
        if self.down:
            raise MemoryUnavailable("memory store unavailable")
        asked = set(_words(query))
        scored = [
            (len(asked & set(_words(m.content))), index, m)
            for index, m in enumerate([*self._recalled, *self._findable])
        ]
        return [m for shared, _, m in sorted(scored, key=lambda s: (-s[0], s[1])) if shared > 0][:MAX_SEARCHED_MEMORIES]

    async def turn_proposals(self) -> Sequence[RecalledMemory]:
        if self.down:
            raise MemoryUnavailable("memory store unavailable")
        return [RecalledMemory(mid, p.scope, p.kind, p.content.strip()) for mid, p in self.proposed.items()]

    async def propose(self, proposal: MemoryProposal) -> ProposedMemory:
        if self.down:
            raise MemoryUnavailable("memory store unavailable")
        content = proposal.content.strip()
        if not content or len(content) > MAX_MEMORY_CHARS or proposal.kind not in MEMORY_KINDS or proposal.scope not in MEMORY_SCOPES:
            raise MemoryRefused("MEMORY_INVALID")
        if proposal.scope not in self._scopes:
            raise MemoryRefused("MEMORY_WRITE_NOT_GRANTED")
        replaces = proposal.replaces
        if replaces is not None and self._scope_of(replaces) != proposal.scope:
            raise MemoryRefused("MEMORY_REPLACE_UNKNOWN")
        if replaces is not None and replaces in self.proposed:
            # Its own proposal never became a memory: correcting it withdraws it.
            del self.proposed[replaces]
            replaces = None
        digest = hashlib.sha256(f"{self._run_id}\0{proposal.scope}\0{proposal.kind}\0{content}".encode()).hexdigest()
        memory_id = f"mem_{digest[:40]}"
        if memory_id in self.proposed:
            return ProposedMemory(memory_id, "pending", created=False)
        if len(self.proposed) >= MAX_PROPOSALS_PER_RUN:
            raise MemoryRefused("MEMORY_LIMIT")
        self.proposed[memory_id] = MemoryProposal(content, proposal.kind, proposal.scope, replaces)
        return ProposedMemory(memory_id, "pending", created=True)

    def approve_forget(self, memory_id: str, interaction_id: str = "ix-forget") -> ForgetApproval:
        """The person approving ``forget_memory(memory_id)``, as the host would find it in the run's journal."""
        digest = args_digest({"memory_id": memory_id})
        self.approved.add((interaction_id, digest))
        return ForgetApproval(interaction_id, digest)

    async def forgettable(self, memory_id: str) -> MemoryScope:
        if self.down:
            raise MemoryUnavailable("memory store unavailable")
        if not self._scopes & {"user", "session"}:
            raise MemoryRefused("MEMORY_WRITE_NOT_GRANTED")
        scope = self._held(memory_id)
        if scope not in ("user", "session"):
            raise MemoryRefused("MEMORY_NOT_FOUND")
        return scope

    async def forget_approved(self, memory_id: str, approval: ForgetApproval) -> bool:
        if self.down:
            raise MemoryUnavailable("memory store unavailable")
        if not self._scopes & {"user", "session"}:
            raise MemoryRefused("MEMORY_WRITE_NOT_GRANTED")
        if (approval.interaction_id, approval.call_args_digest) not in self.approved or (
            approval.call_args_digest != args_digest({"memory_id": memory_id})
        ):
            raise MemoryRefused("MEMORY_FORGET_NOT_APPROVED")
        scope = self._held(memory_id)
        if scope is None:
            return False
        if scope not in ("user", "session"):
            raise MemoryRefused("MEMORY_NOT_FOUND")
        self.forget(memory_id)
        self.proposed.pop(memory_id, None)
        self.forgotten.append(memory_id)
        return True

    def _held(self, memory_id: str) -> MemoryScope | None:
        """The scope of a memory the host still holds for this run: given, findable, or proposed by it."""
        held = next((m.scope for m in [*self._recalled, *self._findable] if m.memory_id == memory_id), None)
        own = self.proposed.get(memory_id)
        return held if held is not None else own.scope if own is not None else None

    def _scope_of(self, memory_id: str) -> str | None:
        """The scope of a memory this run may replace: one it was given or proposed itself."""
        given = next((m.scope for m in self._recalled if m.memory_id == memory_id), None)
        own = self.proposed.get(memory_id)
        return given if given is not None else own.scope if own is not None else None


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


__all__ = ["InMemoryMemorySource"]
