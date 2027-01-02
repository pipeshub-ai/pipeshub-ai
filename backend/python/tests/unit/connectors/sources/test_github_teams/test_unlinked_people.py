"""Who a sync could not link to a person, as the connector tells its admin (``last_permission_warnings``)."""
from __future__ import annotations

import json
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.registry.filters import FilterOperator, SyncFilterKey
from app.connectors.sources.github_teams import users as users_mod
from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
from app.connectors.sources.github_teams.unlinked_people import (
    MAX_NAMED,
    PEOPLE_NOT_LINKED,
    PEOPLE_UNREAD,
    UnlinkedPeople,
)
from app.connectors.sources.github_teams.users import UsersSync
from app.ee.permission_sync.github_teams import GitHubTeamsPermissionsMixin
from tests.support.log_capture import assert_not_logged_mock
from tests.unit.connectors.sources.test_github_teams.conftest import (
    failed_response,
    make_mock_connector,
    make_named_user,
    ok_response,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

UNREAD = {"code": PEOPLE_UNREAD}


def not_linked(*logins: str) -> dict[str, Any]:
    return {"code": PEOPLE_NOT_LINKED, "items": len(logins), "people": list(logins)}


@pytest.fixture(autouse=True)
def _no_profile_from_another_test() -> Iterator[None]:
    users_mod._recent_profiles.clear()
    users_mod._profile_fetch_locks.clear()
    yield
    users_mod._recent_profiles.clear()
    users_mod._profile_fetch_locks.clear()


def refused(status: int) -> MagicMock:
    res = failed_response("refused", status_code=status)
    res.is_rate_limited = False
    return res


class GitHub:
    """One organization, its people by login (None: no public email), and what it refuses."""

    def __init__(self, members: dict[str, str | None], outside: dict[str, str | None] | None = None) -> None:
        self.members, self.outside = members, outside or {}
        self.orgs = ["acme"]
        self.refuses: dict[str, int] = {}
        self.verified: dict[str, str] = {}
        self.stored: str | None = None
        self.ids: dict[str, int] = {}

    def _rows(self, people: dict[str, str | None]) -> MagicMock:
        return ok_response([make_named_user(user_id=self.ids.setdefault(login, len(self.ids) + 1), login=login) for login in people])

    def answer(self, name: str, args: tuple[object, ...]) -> MagicMock:
        if status := self.refuses.get(str(args[0]) if args else "") or self.refuses.get(name):
            return refused(status)
        if name == "list_user_orgs":
            return ok_response([SimpleNamespace(login=login) for login in self.orgs])
        if name == "list_org_members":
            return self._rows(self.members)
        if name == "list_org_outside_collaborators":
            return self._rows(self.outside)
        if name == "get_user":
            login = str(args[0])
            return ok_response(make_named_user(user_id=self.ids[login], login=login, email={**self.members, **self.outside}[login]))
        return refused(422)  # the verified-domain query of an account that is no owner

    async def sync(self, *, orgs: tuple[str, ...] = ("acme",), user_owned: list[SimpleNamespace] | None = None,
                   excluding: list[str] | None = None) -> MagicMock:
        """One run: the people, the collaborators of a repository a user account owns, then the report."""
        c = make_mock_connector()
        c.last_permission_warnings = None
        names = ("list_org_members", "list_org_outside_collaborators", "get_user", "graphql_query")
        by_method = {getattr(c.data_source, n): n for n in names}
        c.runtime.ds_call = AsyncMock(side_effect=lambda method, *args: self.answer(by_method[method], args))
        c.graph = c.data_entities_processor.data_store_provider.graph_provider
        c.graph.get_document = AsyncMock(side_effect=lambda *_a, **_k: {"permissionWarnings": self.stored})
        c.data_entities_processor.stored_permission_warnings = partial(
            DataSourceEntitiesProcessor.stored_permission_warnings, c.data_entities_processor,
        )
        c.users = UsersSync(c)
        if excluding is None:
            c.users._resolve_target_orgs = AsyncMock(return_value=(list(orgs), True))
        else:
            c.data_source.list_user_orgs = AsyncMock()
            by_method[c.data_source.list_user_orgs] = "list_user_orgs"
            c.sync_filters = MagicMock()
            c.sync_filters.get = lambda key: SimpleNamespace(
                value=excluding, operator_value=FilterOperator.NOT_IN, is_empty=lambda: False,
            ) if key == SyncFilterKey.ORG_IDS else None
        await c.users.sync_users()
        if user_owned is not None:
            await c.users.resolve_collaborator_principals({u.id: u for u in user_owned}, owner=orgs[0])
        await GitHubTeamsConnector._report_unlinked_people(c)
        if c.last_permission_warnings is not None:
            self.stored = json.dumps(c.last_permission_warnings) if c.last_permission_warnings else None
        return c


async def test_people_without_an_email_are_counted_and_named() -> None:
    gh = GitHub({"zoe": None, "ann": "ann@example.com", "Bob": None}, outside={"vendor": None})
    c = await gh.sync()
    assert c.last_permission_warnings == [not_linked("Bob", "vendor", "zoe")]
    assert_not_logged_mock(c.logger, "zoe", "vendor")


async def test_the_notice_goes_once_everybody_is_linked() -> None:
    gh = GitHub({"ann": "ann@example.com", "bob": None})
    await gh.sync()
    users_mod._recent_profiles.clear()  # the day a profile is kept is over
    gh.members["bob"] = "bob@example.com"
    assert (await gh.sync()).last_permission_warnings == []


async def test_somebody_who_left_is_not_named_any_more() -> None:
    gh = GitHub({"ann": "ann@example.com", "bob": None})
    await gh.sync()
    del gh.members["bob"]
    assert (await gh.sync()).last_permission_warnings == []


@pytest.mark.parametrize("status", [403, 500])
async def test_a_listing_that_was_not_read_takes_nobody_off_and_says_so(status: int) -> None:
    gh = GitHub({"ann": "ann@example.com"}, outside={"vendor": None})
    await gh.sync()
    gh.refuses["list_org_outside_collaborators"] = status
    assert (await gh.sync()).last_permission_warnings == [not_linked("vendor"), UNREAD]


async def test_nobody_is_called_linked_when_the_first_run_could_not_read_everyone() -> None:
    gh = GitHub({"ann": "ann@example.com"})
    gh.refuses["list_org_outside_collaborators"] = 403
    assert (await gh.sync()).last_permission_warnings == [UNREAD]


async def test_a_person_linked_in_an_incomplete_run_is_taken_off() -> None:
    gh = GitHub({"bob": None}, outside={"vendor": None})
    await gh.sync()
    users_mod._recent_profiles.clear()
    gh.members["bob"] = "bob@example.com"
    gh.refuses["list_org_outside_collaborators"] = 500
    assert (await gh.sync()).last_permission_warnings == [not_linked("vendor"), UNREAD]


async def test_a_profile_that_could_not_be_read_is_not_a_person_without_an_email() -> None:
    gh = GitHub({"ann": "ann@example.com", "bob": "bob@example.com"})
    gh.refuses["bob"] = 502
    assert (await gh.sync()).last_permission_warnings == [UNREAD]


async def test_a_run_that_fails_before_the_people_are_known_keeps_the_notice() -> None:
    gh = GitHub({"bob": None})
    await gh.sync()
    gh.refuses["list_org_members"] = 500
    with pytest.raises(RuntimeError):
        await gh.sync()
    assert json.loads(gh.stored or "") == [not_linked("bob")]


async def test_the_people_of_a_repository_a_user_account_owns_are_its_collaborators() -> None:
    gh = GitHub({"friend": None, "owner": "owner@example.com"})
    gh.refuses["list_org_members"] = 404  # an account, not an organization
    rows = [SimpleNamespace(id=i, login=login, email=None, type="User") for i, login in enumerate(gh.members)]
    gh.ids = {r.login: r.id for r in rows}
    c = await gh.sync(orgs=("owner",), user_owned=rows)
    assert c.last_permission_warnings == [not_linked("friend")]


async def test_an_organization_the_account_cannot_see_is_unread() -> None:
    gh = GitHub({"ann": None})
    gh.refuses["list_org_members"] = 404
    assert (await gh.sync()).last_permission_warnings == [UNREAD]


@pytest.mark.parametrize(("sees", "expected"), [
    (["acme"], []),  # the admin excluded the only one: nobody of it is asked about any more
    ([], [not_linked("bob"), UNREAD]),  # the account sees none: that says nothing about anybody
    (["acme", "other"], [not_linked("bob")]),
])
async def test_only_organizations_the_filter_leaves_out_take_their_people_off(sees: list[str], expected: list[dict[str, object]]) -> None:
    gh = GitHub({"bob": None})
    await gh.sync()
    gh.orgs = sees
    assert (await gh.sync(excluding=["acme"])).last_permission_warnings == expected


async def test_a_stored_notice_that_cannot_be_read_stays_as_it_is() -> None:
    gh = GitHub({"ann": "ann@example.com"})
    gh.refuses["list_org_outside_collaborators"] = 500
    c = await gh.sync()
    c.last_permission_warnings = None
    c.graph.get_document = AsyncMock(side_effect=RuntimeError("the store is down"))
    await GitHubTeamsConnector._report_unlinked_people(c)
    assert c.last_permission_warnings is None


async def test_an_unlicensed_connector_names_nobody() -> None:
    gh = GitHub({"bob": None})
    c = await gh.sync()
    c.data_entities_processor.skips_permission_writes = AsyncMock(return_value=True)
    await GitHubTeamsConnector._report_unlinked_people(c)
    assert c.last_permission_warnings == []


def test_many_people_are_all_counted_and_the_first_named() -> None:
    people = UnlinkedPeople()
    for i in range(MAX_NAMED + 50):
        people.judge(f"user-{i:03}", linked=False)
    (warning,) = people.warnings()
    assert warning["items"] == MAX_NAMED + 50
    assert warning["people"] == [f"user-{i:03}" for i in range(MAX_NAMED)]


def test_a_run_that_could_not_read_everyone_keeps_the_whole_count() -> None:
    before = UnlinkedPeople()
    for i in range(MAX_NAMED + 50):
        before.judge(f"user-{i:03}", linked=False)
    now = UnlinkedPeople()
    now.unread("acme")
    now.judge("user-000", linked=True)
    warning, unread = now.warnings(before.warnings())
    assert unread == UNREAD
    assert warning["items"] == MAX_NAMED + 49
    assert warning["people"] == [f"user-{i:03}" for i in range(1, MAX_NAMED)]


def test_people_behind_the_named_ones_stay_counted_when_all_named_ones_are_linked() -> None:
    stored = [{"code": PEOPLE_NOT_LINKED, "items": 150, "people": [f"user-{i:03}" for i in range(MAX_NAMED)]}]
    people = UnlinkedPeople()
    people.unread("org")
    for login in stored[0]["people"]:
        people.judge(login, linked=True)
    left = [{"code": PEOPLE_NOT_LINKED, "items": 50, "people": []}, UNREAD]
    assert people.warnings(stored) == left
    again = UnlinkedPeople()
    again.unread("org")
    assert again.warnings(left) == left


def test_a_name_written_another_way_is_the_same_person() -> None:
    stored = [not_linked("Ann", "Bob", "zoe")]
    people = UnlinkedPeople()
    people.unread("org")
    people.judge("ann", linked=True)
    people.judge("bob", linked=False)
    assert people.warnings(stored) == [not_linked("bob", "zoe"), UNREAD]


@pytest.mark.parametrize("failure", [403, 502])
async def test_one_repository_of_an_account_does_not_stand_for_another(failure: int) -> None:
    gh = GitHub({"friend": None, "owner": "owner@example.com"})
    gh.refuses["list_org_members"] = 404  # an account, not an organization
    rows = [SimpleNamespace(id=i, login=login, email=None, type="User") for i, login in enumerate(gh.members)]
    gh.ids = {r.login: r.id for r in rows}
    await gh.sync(orgs=("owner",), user_owned=rows)
    named = gh.stored
    c = await gh.sync(orgs=("owner",), user_owned=rows[1:])  # the repository without the friend
    gh.stored = named
    repo = SimpleNamespace(id=2, full_name="owner/b", visibility="private", owner=SimpleNamespace(type="User"))
    c.runtime.ds_call = AsyncMock(return_value=refused(failure))
    c.data_entities_processor.skips_permission_writes = AsyncMock(return_value=False)
    c.data_entities_processor.remove_open_access_from_record_group = AsyncMock()
    projects = GitHubTeamsPermissionsMixin()
    projects.c, projects.logger, projects._unlistable_repos = c, c.logger, []
    assert await projects._repo_permissions("owner", "b", repo) is None
    await GitHubTeamsConnector._report_unlinked_people(c)
    assert c.last_permission_warnings == [not_linked("friend"), UNREAD]


async def test_an_owner_whose_own_profile_was_not_read_stays_unread() -> None:
    gh = GitHub({"owner": "owner@example.com"})
    gh.refuses["list_org_members"] = 404
    gh.ids = {"owner": 1}
    rows = [SimpleNamespace(id=1, login="owner", email=None, type="User")]
    gh.answer = lambda name, args: refused(404 if name == "list_org_members" else 502)
    c = await gh.sync(orgs=("owner",), user_owned=rows)
    await c.users.resolve_collaborator_principals({1: rows[0]}, owner="owner")  # a second repository of the same account
    await GitHubTeamsConnector._report_unlinked_people(c)
    assert c.last_permission_warnings == [UNREAD]
