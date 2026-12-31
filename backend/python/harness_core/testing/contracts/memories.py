"""Contract suite for ``MemorySource`` (P7.3 PY-3).

Subclass :class:`MemorySourceContract` and provide ``memory_world``: a
:class:`MemoryWorld` whose ``source`` builds a run's source with the given
memories pinned (as the host stores them, newest first; one without sources as
learned in a turn that is known to have read nothing) and the given write
scopes granted, and whose ``forget`` deletes a memory from the host's store.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

import pytest

from harness_core.effects.types import args_digest
from harness_core.memories.types import (
    ForgetApproval,
    MemoryProposal,
    MemoryRefused,
    RecalledMemory,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Sequence

    from harness_core.memories.ports import MemorySource
    from harness_core.memories.types import MemoryScope

PREFERENCE = RecalledMemory(
    "mem_pref", "user", "preference", "Prefers answers as short bullet lists.", {"complete": True, "sources": []}
)
FACT = RecalledMemory(
    "mem_fact",
    "session",
    "fact",
    "The quarterly report is due on the 5th.",
    {"complete": True, "sources": []},
)
# A run is given only what was learned from no source; this one it may look up.
FROM_RECORD = RecalledMemory(
    "mem_rec",
    "user",
    "fact",
    "The Q3 plan names Dana.",
    {"complete": True, "sources": [{"kind": "indexed", "recordId": "r1"}]},
)


class MemoryWorld(Protocol):
    def source(
        self, recalled: Sequence[RecalledMemory], write_scopes: Sequence[MemoryScope]
    ) -> Awaitable[MemorySource]: ...

    def forget(self, memory_id: str) -> Awaitable[None]: ...


class MemorySourceContract:
    @pytest.fixture
    def memory_world(self) -> MemoryWorld:
        raise NotImplementedError

    async def test_recall_answers_the_pinned_memories_in_order(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([PREFERENCE, FACT], ["user"])
        recalled = await source.recall()
        assert [(m.memory_id, m.scope, m.kind, m.content) for m in recalled] == [
            (m.memory_id, m.scope, m.kind, m.content) for m in (PREFERENCE, FACT)
        ]
        assert [dict(m.label) for m in recalled] == [dict(PREFERENCE.label), dict(FACT.label)]

    async def test_a_memory_deleted_after_admission_is_not_served(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([PREFERENCE, FACT], ["user"])
        await memory_world.forget(FACT.memory_id)
        assert [m.memory_id for m in await source.recall()] == [PREFERENCE.memory_id]

    async def test_known_answers_what_recall_does_while_nothing_is_withdrawn(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([PREFERENCE, FACT], ["user"])
        await memory_world.forget(FACT.memory_id)
        # The extraction prompt and its `replaces` targets read content, scope and labels from `known`.
        known, recalled = await source.known(), await source.recall()
        assert [(m.memory_id, m.scope, m.kind, m.content, dict(m.label)) for m in known] == [
            (m.memory_id, m.scope, m.kind, m.content, dict(m.label)) for m in recalled
        ]

    async def test_nothing_pinned_recalls_nothing(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([], ["user"])
        assert list(await source.recall()) == []

    async def test_a_proposal_is_pending_with_a_stable_id(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([], ["user"])
        proposal = MemoryProposal("Works in the Berlin office.", "fact", "user")
        first = await source.propose(proposal)
        again = await source.propose(proposal)
        assert first.status == "pending" and first.created
        assert again.memory_id == first.memory_id and not again.created
        other = await source.propose(MemoryProposal("Works in the Paris office.", "fact", "user"))
        assert other.memory_id != first.memory_id

    async def test_mem02_the_turns_proposals_are_listed_once_each(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([], ["user"])
        assert list(await source.turn_proposals()) == []
        proposal = MemoryProposal("Leads the platform team.", "fact", "user")
        made = await source.propose(proposal)
        _ = await source.propose(proposal)
        listed = list(await source.turn_proposals())
        assert [(m.memory_id, m.scope, m.kind, m.content) for m in listed] == [
            (made.memory_id, "user", "fact", "Leads the platform team.")
        ]

    async def test_mem03_a_search_finds_what_the_words_match_and_nothing_else(self, memory_world: MemoryWorld) -> None:
        clean = {"complete": True, "sources": []}
        role = RecalledMemory("mem-role", "user", "fact", "Is the CTO of PipesHub.", clean)
        town = RecalledMemory("mem-town", "user", "fact", "Lives in Pune.", clean)
        source = await memory_world.source([role, town], ["user"])
        found = list(await source.search("What does the CTO own?"))
        assert [(m.content, m.scope, m.kind) for m in found] == [("Is the CTO of PipesHub.", "user", "fact")]
        assert list(await source.search("kafka consumer lag")) == []
        await memory_world.forget(found[0].memory_id)
        assert list(await source.search("CTO")) == []

    async def test_a_memory_looked_up_brings_the_sources_it_was_learned_from(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([PREFERENCE, FROM_RECORD], ["user"])
        found = list(await source.search("Who does the Q3 plan name?"))
        assert [(m.memory_id, dict(m.label)) for m in found] == [(FROM_RECORD.memory_id, dict(FROM_RECORD.label))]

    async def test_a_scope_not_granted_is_refused(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([], ["session"])
        with pytest.raises(MemoryRefused) as refused:
            _ = await source.propose(MemoryProposal("x", "fact", "user"))
        assert refused.value.detail == "MEMORY_WRITE_NOT_GRANTED"

    async def test_invalid_content_is_refused(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([], ["user"])
        with pytest.raises(MemoryRefused) as refused:
            _ = await source.propose(MemoryProposal("x" * 501, "fact", "user"))
        assert refused.value.detail == "MEMORY_INVALID"

    async def test_the_run_cap_is_refused(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([], ["user"])
        for i in range(10):
            _ = await source.propose(MemoryProposal(f"Fact number {i}.", "fact", "user"))
        with pytest.raises(MemoryRefused) as refused:
            _ = await source.propose(MemoryProposal("One too many.", "fact", "user"))
        assert refused.value.detail == "MEMORY_LIMIT"

    async def test_evalfix2_c2_a_proposal_may_replace_a_memory_the_run_was_given(self, memory_world: MemoryWorld) -> None:
        """A correction names the memory it corrects (its id is in the recalled block): it is a new memory, pending
        like any other, that supersedes the old one once the host accepts it."""
        source = await memory_world.source([PREFERENCE, FACT], ["user", "session"])
        proposed = await source.propose(
            MemoryProposal("Prefers answers as numbered lists.", "preference", "user", replaces=PREFERENCE.memory_id)
        )
        assert proposed.status == "pending" and proposed.created
        assert proposed.memory_id != PREFERENCE.memory_id

    async def test_evalfix2_c2_a_replacement_of_its_own_earlier_proposal_is_allowed(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([], ["user"])
        first = await source.propose(MemoryProposal("The office is in Porto.", "fact", "user"))
        second = await source.propose(MemoryProposal("The office is in Lisbon.", "fact", "user", replaces=first.memory_id))
        assert second.created and second.memory_id != first.memory_id

    async def test_evalfix2_c2_replacing_a_memory_not_given_or_in_another_scope_is_refused(
        self, memory_world: MemoryWorld
    ) -> None:
        source = await memory_world.source([PREFERENCE, FACT], ["user", "session"])
        for replaces, scope in (("mem_somebody_else", "user"), (FACT.memory_id, "user"), (PREFERENCE.memory_id, "session")):
            with pytest.raises(MemoryRefused) as refused:
                _ = await source.propose(MemoryProposal("A corrected fact.", "fact", scope, replaces=replaces))  # type: ignore[arg-type]
            assert refused.value.detail == "MEMORY_REPLACE_UNKNOWN", (replaces, scope)


    async def test_mem04_the_person_s_own_memories_may_be_asked_about_by_scope(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([PREFERENCE, FACT], ["user", "session"])
        assert await source.forgettable(PREFERENCE.memory_id) == "user"
        assert await source.forgettable(FACT.memory_id) == "session"
        with pytest.raises(MemoryRefused) as refused:
            _ = await source.forgettable("mem_nobody")
        assert refused.value.detail == "MEMORY_NOT_FOUND"

    async def test_mem04_a_run_that_may_not_keep_memories_may_not_forget_one(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([PREFERENCE], [])
        with pytest.raises(MemoryRefused) as refused:
            _ = await source.forgettable(PREFERENCE.memory_id)
        assert refused.value.detail == "MEMORY_WRITE_NOT_GRANTED"

    async def test_mem04_nothing_is_forgotten_without_the_person_s_approval(self, memory_world: MemoryWorld) -> None:
        source = await memory_world.source([PREFERENCE, FACT], ["user", "session"])
        unasked = ForgetApproval("ix-never-asked", args_digest({"memory_id": PREFERENCE.memory_id}))
        with pytest.raises(MemoryRefused) as refused:
            _ = await source.forget_approved(PREFERENCE.memory_id, unasked)
        assert refused.value.detail == "MEMORY_FORGET_NOT_APPROVED"
        assert PREFERENCE.memory_id in [m.memory_id for m in await source.recall()]


__all__ = ["FACT", "FROM_RECORD", "PREFERENCE", "MemorySourceContract", "MemoryWorld"]
