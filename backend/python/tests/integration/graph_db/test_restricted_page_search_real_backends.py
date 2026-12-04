"""Against real servers: under people or types, nothing the reader sees depends on a record they cannot read: a page
they cannot open never takes a top-k place from one they can, never changes an entity filter's or an empty range's
answer, and never counts toward "too broad"; in their own org, from another org, and for a delegated caller. Cases in
``restricted_page_support``; PostgreSQL in ``postgres/test_restricted_page_search.py``.
"""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import provenance_property_support as provenance_cases
from tests.integration.graph_db import restricted_page_support as cases
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


@pytest.mark.parametrize("which", sorted(cases.FILTERS))
@pytest.mark.parametrize("case", cases.CASES)
async def test_restricted_page_search(store: GraphStore, case: str, which: str) -> None:
    await getattr(cases, f"check_{case}")(store, which)


@pytest.mark.parametrize("which", sorted(cases.FILTERS))
async def test_too_broad_counts_only_readable_records(store: GraphStore, which: str, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_too_broad_counts_only_readable_records(store, which, monkeypatch)


async def test_generated_worlds_answer_as_without_unreadable_records(store: GraphStore) -> None:
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await cases.check_generated_worlds_answer_as_without_unreadable_records(store, range(seed, seed + 6))


@pytest.mark.parametrize("which", sorted(cases.SHARED_FILTERS))
async def test_shared_vrid_decided_by_the_readable_copy_only(store: GraphStore, which: str) -> None:
    await cases.check_shared_vrid_decided_by_the_readable_copy_only(store, which)


@pytest.mark.parametrize("case", cases.COPY_CASES)
async def test_copies_of_one_content(store: GraphStore, case: str) -> None:
    await getattr(cases, f"check_{case}")(store)


async def test_generated_copies_answer_as_without_unreadable_records(store: GraphStore) -> None:
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await cases.check_generated_copies_answer_as_without_unreadable_records(store, range(seed, seed + 6))


async def test_generated_delegated_copies_answer_as_without_unreadable_records(store: GraphStore) -> None:
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await cases.check_generated_delegated_copies_answer_as_without_unreadable_records(store, range(seed, seed + 4))


async def test_generated_two_party_delegated_answers(store: GraphStore) -> None:
    """Unreadable-records property (delegated, publications on): only copies both people may read decide and are cited; full equals the world
    without every record either cannot read. Fresh seeds nightly (``RESTRICTED_WORLD_SEED_BASE``)."""
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await cases.check_generated_two_party_delegated_answers(store, range(seed, seed + 6))


async def test_generated_worlds_show_the_same_provenance(store) -> None:  # noqa: ANN001
    """Unreadable-records property: a hit's dates, trail and people are those of the world without the records the reader cannot open."""
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await provenance_cases.check_generated_worlds_show_the_same_provenance(store, range(seed, seed + 4))


async def test_shared_vrid_shows_the_readable_copys_people(store) -> None:
    await provenance_cases.check_shared_vrid_shows_the_readable_copys_people(store)


async def test_hierarchy_worlds_show_the_same_trails(store) -> None:  # noqa: ANN001
    """Unreadable-records property: a hit's folder trail is the one of the world without the folders the reader cannot read."""
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await provenance_cases.check_hierarchy_worlds_show_the_same_trails(store, range(seed, seed + 6))


async def test_two_viewers_see_their_own_trails(store) -> None:  # noqa: ANN001
    """The unreadable-records property for a shared chat's sources (``/chat/records/access``), per viewer, with and without a connected app limit."""
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await provenance_cases.check_two_viewers_see_their_own_trails(store, range(seed, seed + 3))


@pytest.mark.parametrize("case", provenance_cases.CUT_OFF_CASES)
async def test_cut_off_trail_starts_at_the_app(store, case: str) -> None:
    """A file shared out of a folder or a drive the reader cannot read: the trail still starts at its own app."""
    await provenance_cases.check_cut_off_trail_starts_at_the_app(store, case)
