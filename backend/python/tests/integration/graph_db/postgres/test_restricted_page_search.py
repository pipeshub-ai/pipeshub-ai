"""PostgreSQL: the same cases as ``tests/integration/graph_db/test_restricted_page_search_real_backends.py``. Needs a
migrated database: PG_CORE_URL, PG_POOLER=none.

PIN, not a regression test: the enumeration applies a page's own access rule, on PostgreSQL as on the other stores
(``restricted_page_support.ENUMERATION_ADMITS_RESTRICTED``), so the restricted-page search cases pass with or without the
reader check and pin that the answer stays identical if the enumeration changes. The delegated case hands the page to the
check by its id, so it fails without that check. Its ``checked``
assertion, the generated worlds and the copies of one content (a copy's department, type, connector or author never
decides through another copy) hold on every store.
"""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import provenance_property_support as provenance_cases
from tests.integration.graph_db import restricted_page_support as cases
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


@pytest.mark.parametrize("which", sorted(cases.FILTERS))
@pytest.mark.parametrize("case", cases.CASES)
async def test_restricted_page_search(store: PgStore, case: str, which: str) -> None:
    await getattr(cases, f"check_{case}")(store, which)


@pytest.mark.parametrize("which", sorted(cases.FILTERS))
async def test_too_broad_counts_only_readable_records(store: PgStore, which: str, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_too_broad_counts_only_readable_records(store, which, monkeypatch)


async def test_generated_worlds_answer_as_without_unreadable_records(store: PgStore) -> None:
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await cases.check_generated_worlds_answer_as_without_unreadable_records(store, range(seed, seed + 6))


@pytest.mark.parametrize("which", sorted(cases.SHARED_FILTERS))
async def test_shared_vrid_decided_by_the_readable_copy_only(store: PgStore, which: str) -> None:
    await cases.check_shared_vrid_decided_by_the_readable_copy_only(store, which)


@pytest.mark.parametrize("case", cases.COPY_CASES)
async def test_copies_of_one_content(store: PgStore, case: str) -> None:
    await getattr(cases, f"check_{case}")(store)


async def test_generated_copies_answer_as_without_unreadable_records(store: PgStore) -> None:
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await cases.check_generated_copies_answer_as_without_unreadable_records(store, range(seed, seed + 6))


async def test_generated_delegated_copies_answer_as_without_unreadable_records(store: PgStore) -> None:
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await cases.check_generated_delegated_copies_answer_as_without_unreadable_records(store, range(seed, seed + 4))


async def test_generated_two_party_delegated_answers(store: PgStore) -> None:
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await cases.check_generated_two_party_delegated_answers(store, range(seed, seed + 6))


async def test_generated_worlds_show_the_same_provenance(store) -> None:
    """Unreadable-records property: a hit's dates, trail and people are those of the world without the records the reader cannot open."""
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await provenance_cases.check_generated_worlds_show_the_same_provenance(store, range(seed, seed + 4))


async def test_shared_vrid_shows_the_readable_copys_people(store) -> None:
    await provenance_cases.check_shared_vrid_shows_the_readable_copys_people(store)


async def test_hierarchy_worlds_show_the_same_trails(store) -> None:
    """Unreadable-records property: a hit's folder trail is the one of the world without the folders the reader cannot read."""
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await provenance_cases.check_hierarchy_worlds_show_the_same_trails(store, range(seed, seed + 6))


async def test_two_viewers_see_their_own_trails(store) -> None:
    """The unreadable-records property for a shared chat's sources (``/chat/records/access``), per viewer, with and without a connected app limit."""
    seed = int(os.environ.get("RESTRICTED_WORLD_SEED_BASE") or 0)
    await provenance_cases.check_two_viewers_see_their_own_trails(store, range(seed, seed + 3))


@pytest.mark.parametrize("case", provenance_cases.CUT_OFF_CASES)
async def test_cut_off_trail_starts_at_the_app(store, case: str) -> None:
    """A file shared out of a folder or a drive the reader cannot read: the trail still starts at its own app."""
    await provenance_cases.check_cut_off_trail_starts_at_the_app(store, case)
