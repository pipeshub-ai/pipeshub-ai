"""One active owner stays on a collection when its owners give up the role at the same moment, on PostgreSQL: the twin of
../test_kb_last_owner_real_backends.py.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none; without it each case skips.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.kb_last_owner_support import (
    OwnedCollection,
    the_last_owner_stays_when_the_other_left_after_the_transaction_began,
    the_same_owner_changed_twice_at_once_is_no_refusal,
    two_owners_who_leave_at_once_leave_one,
)

from .test_identity import w  # noqa: F401  (the fixture)

if TYPE_CHECKING:
    from .test_access import World

pytestmark = [pytest.mark.integration, pytest.mark.parametrize("how", ["update", "remove"])]


@pytest.fixture
def world(w: World) -> OwnedCollection:  # noqa: F811
    return OwnedCollection(w.p, w.org)      # `w` deletes the whole org afterwards


async def test_the_last_owner_stays_when_the_other_left_after_the_transaction_began(
    world: OwnedCollection, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    await the_last_owner_stays_when_the_other_left_after_the_transaction_began(world, monkeypatch, how)


async def test_two_owners_who_leave_at_once_leave_one(world: OwnedCollection, how: str) -> None:
    await two_owners_who_leave_at_once_leave_one(world, how)


async def test_the_same_owner_changed_twice_at_once_is_no_refusal(
    world: OwnedCollection, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    await the_same_owner_changed_twice_at_once_is_no_refusal(world, monkeypatch, how)
