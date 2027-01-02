"""Products become Private while the connected account does not see everybody: who reads them then."""
from __future__ import annotations

import pytest

from tests.unit.connectors.sources.salesforce_http_world import (
    ADMIN,
    ANOTHER_REP,
    PEOPLE,
    PRODUCT,
    PRODUCTS,
    REP,
    SEES_ALL,
    VIEW_ALL_ON_EACH,
    HttpWorld,
)

ADMIN_EMAIL = "admin@example.com"
# The account goes on seeing two of the people; this one is not among them.
UNSEEN = list(PEOPLE)[-1]


def _readers(world: HttpWorld) -> set[str]:
    """Who can open the product, by themselves or through the group of the products."""
    through_it = world.trash.group_readers(PRODUCTS) if PRODUCTS in world.trash.inherits_from(PRODUCT) else set()
    return world.trash.readers(PRODUCT) | through_it


@pytest.mark.parametrize("sync", ["sync", "full_sync"])
async def test_who_the_account_does_not_see_keeps_them_for_two_weeks(monkeypatch: pytest.MonkeyPatch, sync: str) -> None:
    """Nobody can ask Salesforce about these people. Of those the account sees, the answer counts at once."""
    world = await HttpWorld(monkeypatch).start()
    await world.sync()
    everybody = {ADMIN_EMAIL, *PEOPLE.values()}
    assert _readers(world) == everybody

    world.org.rights[ADMIN] = VIEW_ALL_ON_EACH - {"ViewAllUsers"}
    world.org.sees[ADMIN] = {REP, ANOTHER_REP, PRODUCT}
    world.org.products_open = False
    for person in (ADMIN, REP):
        world.org.share(PRODUCT, person, "Read")
    for day in (0, 1, 13):
        world.org.days = day
        await getattr(world, sync)()
        assert _readers(world) == everybody - {PEOPLE[ANOTHER_REP]}, f"day {day}"

    world.org.days = 15
    await getattr(world, sync)()
    assert _readers(world) == {ADMIN_EMAIL, PEOPLE[REP]}, "then what nobody can check is over"

    world.org.rights[ADMIN] = SEES_ALL
    world.org.share(PRODUCT, UNSEEN, "Read")
    await getattr(world, sync)()
    assert _readers(world) == {ADMIN_EMAIL, PEOPLE[REP], PEOPLE[UNSEEN]}
