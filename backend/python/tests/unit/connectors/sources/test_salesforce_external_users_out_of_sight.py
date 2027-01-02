"""Files for internal users only (test_salesforce_internal_files.py) while the connected account does not see everything any
more (test_salesforce_account_sees_less.py): what an external user held before is kept unread, and may still be there.

Pia is a partner user of Salesforce with an account here."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest

from tests.support.trash_store import LIVE
from tests.unit.connectors.sources.salesforce_http_world import (
    ADMIN,
    DEAL,
    DEAL_FILE,
    DEALS,
    PEOPLE,
    REP,
    VIEW_ALL_ON_EACH,
    HttpWorld,
    refused,
)
from tests.unit.connectors.sources.test_salesforce_account_sees_less import (
    _sees_all_again,
)

if TYPE_CHECKING:
    import httpx

    from tests.unit.connectors.sources.salesforce_http_world import Asked

PIA = PEOPLE[REP]


def _account(world: HttpWorld, *, on: bool) -> None:
    for user in world.trash.graph.collections["users"].values():
        if user["email"] == PIA:
            user["isActive"] = on


def _opens(world: HttpWorld, item: str) -> set[str]:
    """Who opens it, by a grant of their own or through what it takes its access from."""
    if world.trash.where(item) != LIVE:
        return set()
    found = world.trash.readers(item)
    for above in world.trash.inherits_from(item):
        found |= _opens(world, above) if world.trash.row(above) else world.trash.group_readers(above)
    return found


class TestWhileHerAccessIsKeptOutOfSight:
    """Her account is switched off, so nobody is an external user. But what she held is not rewritten, so the files for
    internal users only stay closed: her account can be switched on again at any time."""

    @pytest.fixture
    async def world(self, monkeypatch: pytest.MonkeyPatch) -> HttpWorld:
        world = HttpWorld(monkeypatch)
        world.org.rows["User"][REP]["UserType"] = "PowerPartner"
        world.org.rows["ContentDocumentLink"][DEAL_FILE]["Visibility"] = "InternalUsers"
        await world.start()
        for _ in range(2):      # the first sync reads everything, and only the next one looks at the links
            await world.sync()
        assert PIA in world.trash.readers(DEAL)
        assert not _opens(world, DEAL_FILE)
        return world

    async def test_as_she_is_not_shown(self, world: HttpWorld) -> None:
        world.org.rights[ADMIN] = VIEW_ALL_ON_EACH - {"ViewAllUsers"}
        world.org.sees[ADMIN] = {ADMIN, *PEOPLE} - {REP}
        _account(world, on=False)

        for _ in range(3):
            await world.sync()
            assert PIA in world.trash.readers(DEAL), "what this is about"
            assert PIA not in _opens(world, DEAL_FILE)

        _sees_all_again(world)
        for _ in range(3):
            await world.sync()
        assert PIA not in world.trash.readers(DEAL)
        assert _opens(world, DEAL_FILE) == {*PEOPLE.values()} - {PIA}, "the last of it is gone, so the files come back"

    async def test_as_the_record_is_not_shown(self, world: HttpWorld) -> None:
        """Once it is shown again its files are looked at first and its access after that. Here Salesforce does not answer
        then, and she is back by that time."""
        world.org.rights[ADMIN] = VIEW_ALL_ON_EACH - {"Opportunity"}
        world.org.sees[ADMIN] = {*DEALS} - {DEAL}
        _account(world, on=False)
        for _ in range(2):
            await world.sync()
            assert PIA in world.trash.readers(DEAL), "what this is about"
        _sees_all_again(world)
        met: list[str] = []

        def trouble(_n: int, asked: Asked) -> httpx.Response | None:
            if "Email, UserType FROM User WHERE IsActive = true" not in asked.soql:
                return None
            met.append(asked.soql)
            _account(world, on=True)
            return refused(503, "SERVER_UNAVAILABLE")

        world.org.trouble = trouble
        with contextlib.suppress(Exception):
            await world.sync()

        assert met
        assert PIA in world.trash.readers(DEAL)
        assert PIA not in _opens(world, DEAL_FILE)
