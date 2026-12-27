"""First-turn prefetch: readers with the same access, the same question, the same cited sources.

``prefetch_retrieval`` over the real ``RetrievalService`` and the real flatten, render and citation steps (tests/support/cross_user_hash_probe.py;
only the blob read is stubbed), then a model with no randomness that cites the first references of the context it was given. The cited
sources, the references and the context text must be the same for both readers and on every run; the reader with one more direct grant is
given that record and the others are not.
"""

from __future__ import annotations

import pytest

from tests.support import cross_user_hash_probe as probe
from tests.support import cross_user_world as world


async def test_equal_access_same_citations_context_and_references() -> None:
    runs = {user: [await probe.prefetch(user) for _ in range(3)] for user in (world.USER_U, world.USER_W)}

    first = runs[world.USER_U][0]
    assert first["refs"] and first["chunks"], "nothing was cited: the test proves nothing"
    for user, seen in runs.items():
        for run in seen:
            assert run == first, f"{user} was given other sources, references or text"


async def test_a_reader_with_a_direct_grant_is_given_it_and_the_others_are_not() -> None:
    contexts = {user: (await probe.prefetch(user, limit=60))["context"] for user in (world.USER_U, world.USER_V, world.USER_W)}

    assert world.EXTRA in contexts[world.USER_V]
    assert world.EXTRA not in contexts[world.USER_U] and world.EXTRA not in contexts[world.USER_W]


@pytest.mark.parametrize("user", [world.USER_U, world.USER_V])
async def test_the_cited_sources_are_ones_the_reader_may_read(user: str) -> None:
    run = await probe.prefetch(user)
    readable = {f"rec-{v}" for v in world.readable(user)}
    assert run["tool_records"] and set(run["tool_records"]) <= readable
