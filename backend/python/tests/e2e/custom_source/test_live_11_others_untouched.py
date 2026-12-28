"""Scenario 11: existing connectors and Collections of the same install answer as before.

The org file names questions about them (`baseline`: kind `collection` or `connector`, and a question with a stable
answer), prepared by whoever set the install up.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from world import World

Results = dict[tuple[str, str], tuple[int, tuple[str, ...]]]


def ask_all(world: World) -> Results:
    """The records each person gets, in order of their id: passages of equal score may swap places."""
    found: Results = {}
    for name, person in {**world.org.people, "admin": world.org.admin}.items():
        for about in world.org.baseline:
            reply = person.search(about["question"])
            hits = json.loads(reply.text)["searchResponse"]["searchResults"] if reply.status == 200 else []
            found[name, about["question"]] = (reply.status, tuple(sorted({h["metadata"]["recordId"] for h in hits})))
    return found


def test_other_sources_answer_as_before(world: World) -> None:
    kinds = {b["kind"] for b in world.org.baseline}
    if kinds != {"collection", "connector"}:
        pytest.fail("The org file has no baseline questions for both an existing connector and a Collection")
    before = ask_all(world)
    for about in world.org.baseline:
        question = about["question"]
        assert any(hits for (_name, asked), (_status, hits) in before.items() if asked == question), f"'{question}' finds nothing for anybody"
    assert ask_all(world) == before, "the baseline is not stable by itself"
    acme = world.crm.folder("Acme", only=("dana",))
    world.crm.entry("note", "Plan", acme)
    world.crm.entry("file", "Contract", acme)
    world.push.everything()
    world.answers.compare()
    assert ask_all(world) == before, "with the source"
    world.org.remove(world.source)
    assert ask_all(world) == before, "after its removal"
