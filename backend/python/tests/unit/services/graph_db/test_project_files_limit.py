"""``limit_grants``: which grants on a project's files go or are lowered. The stores' own tests run it against real databases."""

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.common.project_files_limit import HeldGrant, limit_grants

USERS, TEAMS, ORGS = CollectionNames.USERS.value, CollectionNames.TEAMS.value, CollectionNames.ORGS.value
OWNER = HeldGrant("owner", USERS, "u-1", "OWNER")
GIVES = {"u-1": "OWNER", "u-2": "WRITER", "u-3": "READER"}


@pytest.mark.parametrize(("held", "remove", "lower"), [
    (HeldGrant("g", USERS, "u-2", "WRITER"), [], []),
    (HeldGrant("g", USERS, "u-2", "READER"), [], []),
    (HeldGrant("g", USERS, "u-3", "WRITER"), [], ["READER"]),
    (HeldGrant("g", USERS, "u-3", "OWNER"), [], ["READER"]),
    (HeldGrant("g", USERS, "u-3", "SOMETHING_NEW"), ["g"], []),
    (HeldGrant("g", USERS, "u-9", "READER"), ["g"], []),
    (HeldGrant("g", USERS, "u-9", None), ["g"], []),
    (HeldGrant("g", USERS, "u-9", "OWNER"), ["g"], []),
    (HeldGrant("g", USERS, None, "READER"), ["g"], []),
    (HeldGrant("g", TEAMS, "t-1", None), [], []),
    (HeldGrant("g", TEAMS, "t-1", "READER"), [], []),
    (HeldGrant("g", TEAMS, "t-1", "WRITER"), [], ["READER"]),
    (HeldGrant("g", TEAMS, "t-1", "OWNER"), [], ["READER"]),
    (HeldGrant("g", TEAMS, "t-3", None), [], []),
    (HeldGrant("g", TEAMS, "t-3", "READER"), [], []),
    (HeldGrant("g", TEAMS, "t-3", "WRITER"), [], []),
    (HeldGrant("g", TEAMS, "t-3", "SOMETHING_NEW"), ["g"], []),
    (HeldGrant("g", TEAMS, "t-2", None), ["g"], []),
    (HeldGrant("g", TEAMS, "t-2", "OWNER"), ["g"], []),
    (HeldGrant("g", TEAMS, "u-2", None), ["g"], []),
    (HeldGrant("g", TEAMS, None, None), ["g"], []),
    (HeldGrant("g", ORGS, "org-1", "READER"), ["g"], []),
])
def test_only_what_is_more_than_given_goes_or_is_lowered(held: HeldGrant, remove: list, lower: list) -> None:
    limit = limit_grants([OWNER, held], GIVES, {"t-1": "READER", "t-3": "WRITER"})
    assert (limit.remove, [role for _, role in limit.lower], limit.owners_left) == (remove, lower, 0)


def test_the_last_owner_stays_until_the_named_one_has_a_grant() -> None:
    former = HeldGrant("former", USERS, "u-9", "OWNER")
    assert limit_grants([former, HeldGrant("g", USERS, "u-8", "READER")], GIVES, {}) == (["g"], [], 1, False)
    assert limit_grants([former, OWNER], GIVES, {}) == (["former"], [], 0, True)


def test_a_teams_level_does_not_wait_for_an_owner() -> None:
    limit = limit_grants([HeldGrant("former", USERS, "u-9", "OWNER"), HeldGrant("g", TEAMS, "t-1", "OWNER")], GIVES, {"t-1": "READER"})
    assert ([role for _, role in limit.lower], limit.owners_left) == (["READER"], 1)


def test_no_owner_is_kept_when_none_is_named() -> None:
    held = [HeldGrant("a", USERS, "u-1", "WRITER"), HeldGrant("b", USERS, "u-2", "OWNER"), HeldGrant("c", USERS, "u-9", "OWNER")]
    limit = limit_grants(held, {**GIVES, "u-1": "WRITER"}, {})
    assert (limit.remove, limit.lower, limit.owners_left, limit.owned) == (["c"], [(held[1], "WRITER")], 0, False)


@pytest.mark.parametrize("held", [
    HeldGrant("g", USERS, None, "OWNER"),
    HeldGrant("g", ORGS, "org-1", "OWNER"),
    HeldGrant("g", ORGS, None, "OWNER"),
])
def test_only_a_user_of_the_organization_is_kept_as_an_owner(held: HeldGrant) -> None:
    former = HeldGrant("former", USERS, "u-9", "OWNER")
    assert limit_grants([held], GIVES, {}) == (["g"], [], 0, False)
    assert limit_grants([held, former], GIVES, {}) == (["g"], [], 1, False)
