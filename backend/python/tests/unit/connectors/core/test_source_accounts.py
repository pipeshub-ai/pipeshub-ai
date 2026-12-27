"""A new source account that takes a deleted account's address (a new source id, the same address) reads nothing
PipesHub granted the old one, on every connector whose users are accounts of the source. Microsoft, for one: "The new
account is assigned a new ID value even though the UPN is the same"
(https://learn.microsoft.com/en-us/troubleshoot/sharepoint/sharing-and-permissions/fix-site-user-id-mismatch)."""

import asyncio
import contextlib
import itertools
import json
import logging
import random
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.source_accounts import (
    BUCKETS,
    SourceAccounts,
    _bucket,
    grant_fence,
    source_accounts_key,
)
from app.connectors.core.base.sync_point.sync_point import SyncDataPointType, SyncPoint
from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
from app.connectors.core.sync.run_context import reset_run_sync_id, set_run_sync_id
from app.core.org_context import for_org
from app.models.entities import AppUser
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.settle import settle

CONNECTOR = "c1"


def _user(email: str, sid: str, app: Connectors = Connectors.JIRA) -> AppUser:
    return AppUser(app_name=app, connector_id=CONNECTOR, source_user_id=sid, email=email, full_name=email)


class _Config:
    def __init__(self) -> None:
        self.saved: dict[str, object] = {}
        self.reads = 0

    async def get_config(self, key: str, default: object = None, **_: object) -> object:
        self.reads += 1
        return self.saved.get(key, default)

    async def set_config(self, key: str, value: object, **_: object) -> bool:
        self.saved[key] = value
        return True

    async def compare_and_set_config(self, key: str, expected: object, new: object) -> bool:
        if self.saved.get(key) != expected:
            return False
        return await self.set_config(key, new)


class _Directory:
    """PipesHub's side: one user per address, and the account each user is linked to (``userAppRelation``)."""

    def __init__(self) -> None:
        self.nodes: dict[str, str] = {}      # email -> PipesHub user id
        self.links: dict[str, str] = {}      # PipesHub user id -> source account id
        self.calls: list[tuple] = []
        self.processor = MagicMock()
        self.processor.get_app_user_links = AsyncMock(side_effect=self._links)
        self.processor.get_user_by_email = AsyncMock(side_effect=self._by_email)
        self.processor.remove_user_access_to_connector = AsyncMock(side_effect=self._remove)
        self.processor.owe_full_sync = AsyncMock()
        self.deleted: dict[str, str] = {}    # the source's deleted accounts: address -> source id

    async def _links(self, _connector_id: str) -> list[SimpleNamespace]:
        email_of = {node: e for e, node in self.nodes.items()}
        return [SimpleNamespace(id=i, source_user_id=s, email=email_of.get(i)) for i, s in self.links.items()]

    async def deleted_users(self) -> dict[str, str]:
        return dict(self.deleted)

    async def _by_email(self, email: str, **_: object) -> object | None:
        node = self.nodes.get(email.lower())
        return SimpleNamespace(id=node, email=email) if node else None

    async def _remove(self, connector_id: str, email: str, **_: object) -> int:
        self.calls.append(("remove", email))
        return 3

    def link(self, users: list[AppUser]) -> None:
        self.calls.append(("link", [u.source_user_id for u in users]))
        for u in users:
            node = self.nodes.setdefault(u.email.lower(), f"node-{u.email}")
            self.links[node] = u.source_user_id


@pytest.fixture
def world() -> tuple[_Directory, SourceAccounts, _Config]:
    config = _Config()
    directory = _Directory()
    accounts = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"),
                              deleted_users=directory.deleted_users)
    return directory, accounts, config


async def _admit(directory: _Directory, accounts: SourceAccounts, users: list[AppUser]) -> None:
    """What ``on_new_app_users`` does: the check, then the link."""
    if await accounts.before_link(users):
        directory.link(users)


def _asked(owe: AsyncMock, *, changes: int) -> None:
    """A full sync was asked for by this many changes, each time before and after the change is saved."""
    assert owe.await_args_list == [call(CONNECTOR)] * (2 * changes)


def _withdraw(directory: _Directory, sid: str) -> None:
    """``withdraw_app_user_access``: the link goes, the grants stay (a restored account gets them back)."""
    directory.links = {node: s for node, s in directory.links.items() if s != sid}


def _saved(config: _Config) -> dict:
    """Every bucket of the saved state, merged."""
    merged: dict[str, dict] = {"linked": {}, "reused": {}}
    for bucket in range(BUCKETS):
        for part, values in (config.saved.get(source_accounts_key(CONNECTOR, bucket)) or {}).items():
            merged.setdefault(part, {}).update(values)
    return merged


@pytest.mark.asyncio
async def test_an_address_taken_by_a_new_account_in_the_same_run_loses_the_old_accounts_grants_first(world) -> None:
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])
    directory.calls.clear()

    await _admit(directory, accounts, [_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])

    assert directory.calls == [("remove", "ana@x.com"), ("link", ["new-oid", "bo-oid"])]


@pytest.mark.asyncio
async def test_an_address_taken_after_the_old_account_was_withdrawn_loses_its_grants_too(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])
    _withdraw(directory, "old-oid")          # deleted: a later run
    await _admit(directory, accounts, [_user("bo@x.com", "bo-oid")])
    directory.calls.clear()

    await _admit(directory, accounts, [_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])

    assert directory.calls[0] == ("remove", "ana@x.com")
    assert _saved(config)["reused"] == {"ana@x.com": "new-oid"}


@pytest.mark.asyncio
async def test_two_live_accounts_listed_with_one_address_are_no_change_of_hands(world) -> None:
    """A source may list two live accounts with one address (here in different case). Run after run, in either order,
    nothing is removed, the address is not marked re-used, grants naming either account still pass, and once the first
    run is saved nothing is saved again."""
    directory, accounts, config = world
    pair = [_user("dave@x.com", "acc-dave-new"), _user("DAVE@x.com", "acc-dave-twin")]
    await _admit(directory, accounts, pair)
    saved = _saved(config)
    config.set_config = AsyncMock(side_effect=AssertionError("nothing changed, nothing saved"))

    for _ in range(3):
        await _admit(directory, accounts, pair)
        await _admit(directory, accounts, list(reversed(pair)))

    assert [c for c in directory.calls if c[0] == "remove"] == []
    assert saved == {"reused": {}, "linked": {"dave@x.com": "acc-dave-new"},
                     "shared": {"dave@x.com": ["acc-dave-new", "acc-dave-twin"]}}
    await accounts.ensure_loaded()
    assert accounts.admits("dave@x.com", "acc-dave-new") and accounts.admits("Dave@x.com", "acc-dave-twin")
    assert accounts.admits("dave@x.com", None)


@pytest.mark.asyncio
async def test_a_new_account_listed_alone_after_two_live_ones_still_takes_the_address_over(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-a"), _user("dave@x.com", "acc-b")])
    directory.calls.clear()

    await _admit(directory, accounts, [_user("dave@x.com", "acc-c")])

    assert directory.calls == [("remove", "dave@x.com"), ("link", ["acc-c"])]
    assert _saved(config)["reused"] == {"dave@x.com": "acc-c"}


@pytest.mark.asyncio
async def test_an_old_account_gone_with_two_live_accounts_listed_is_a_change_of_hands_once(world) -> None:
    """The address's account is gone and two live accounts are listed with it: its grants go once, and grants naming
    either live account are taken while one naming only the address is not."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-old")])
    directory.calls.clear()
    pair = [_user("dave@x.com", "acc-b"), _user("DAVE@x.com", "acc-c")]

    for _ in range(3):
        await _admit(directory, accounts, pair)

    assert [c for c in directory.calls if c[0] == "remove"] == [("remove", "dave@x.com")]
    assert _saved(config)["reused"] == {"dave@x.com": ["acc-b", "acc-c"]}
    await accounts.ensure_loaded()
    assert accounts.admits("dave@x.com", "acc-b") and accounts.admits("dave@x.com", "acc-c")
    assert not accounts.admits("dave@x.com", "acc-old") and not accounts.admits("dave@x.com", None)


@pytest.mark.asyncio
async def test_a_stored_link_to_a_replaced_account_is_judged_once(world) -> None:
    """A second PipesHub user with the address (in other case) keeps its link to the replaced account: the change of hands
    is judged once, not again on every listing."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-old")])
    links = directory.processor.get_app_user_links.side_effect

    async def with_stale_link(connector_id: str) -> list[SimpleNamespace]:
        return [*await links(connector_id), SimpleNamespace(id="node-twin", source_user_id="acc-old", email="DAVE@x.com")]

    directory.processor.get_app_user_links.side_effect = with_stale_link
    pair = [_user("dave@x.com", "acc-b"), _user("DAVE@x.com", "acc-c")]
    for _ in range(3):
        await _admit(directory, accounts, pair)

    assert [c for c in directory.calls if c[0] == "remove"] == [("remove", "dave@x.com")]


@pytest.mark.asyncio
async def test_an_account_that_stays_listed_after_sharing_an_address_keeps_it(world) -> None:
    """Of two live accounts listed with an address, the one still listed later is no change of hands, whichever one the
    address was noted with; after an earlier change of hands it is still admitted by id."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "acc-a"), _user("ana@x.com", "acc-b")])
    await _admit(directory, accounts, [_user("ana@x.com", "acc-b")])

    await _admit(directory, accounts, [_user("dave@x.com", "acc-old")])
    await _admit(directory, accounts, [_user("dave@x.com", "acc-c"), _user("dave@x.com", "acc-b")])
    await _admit(directory, accounts, [_user("dave@x.com", "acc-b")])

    assert [c for c in directory.calls if c[0] == "remove"] == [("remove", "dave@x.com")]
    await accounts.ensure_loaded()
    assert accounts.admits("dave@x.com", "acc-b") and not accounts.admits("dave@x.com", "acc-old")


@pytest.mark.asyncio
async def test_a_shared_address_split_over_the_pages_of_one_run_is_no_change_of_hands(world) -> None:
    """A connector that lists users a page per call: the run is judged as one listing, in either page order."""
    directory, accounts, _ = world
    for run, pages in (("r1", ("acc-b", "acc-c")), ("r2", ("acc-c", "acc-b")), ("r3", ("acc-b", "acc-c"))):
        token = set_run_sync_id(run)
        try:
            for sid in pages:
                await _admit(directory, accounts, [_user("dave@x.com", sid), _user(f"{sid}@x.com", sid)])
        finally:
            reset_run_sync_id(token)
    assert [c for c in directory.calls if c[0] == "remove"] == []


async def _pages(directory: _Directory, accounts: SourceAccounts, run: str, *pages: list[AppUser], full: bool = True) -> None:
    """One sync run whose user listing comes a page per call: a full sync's (every user listed), or an incremental one."""
    token = set_run_sync_id(run)
    directory.processor._full_sync_run = (lambda _c: FullSyncSeen()) if full else (lambda _c: None)
    try:
        for page in pages:
            await _admit(directory, accounts, page)
    finally:
        directory.processor._full_sync_run = lambda _c: None
        reset_run_sync_id(token)


@pytest.mark.asyncio
async def test_an_old_account_gone_with_its_successors_on_two_pages_is_a_change_of_hands_once(world) -> None:
    """Judged once the listing is whole: before the run's first grant write, not at the first page."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-old")])
    directory.calls.clear()
    await _pages(directory, accounts, "r1", [_user("dave@x.com", "acc-b")], [_user("dave@x.com", "acc-c")])
    assert [c for c in directory.calls if c[0] == "remove"] == [], "nothing is removed while the listing may go on"

    async with grant_fence().shared():
        pass

    assert [c for c in directory.calls if c[0] == "remove"] == [("remove", "dave@x.com")]
    assert _saved(config)["reused"] == {"dave@x.com": ["acc-b", "acc-c"]}
    await accounts.ensure_loaded()
    assert accounts.admits("dave@x.com", "acc-b") and not accounts.admits("dave@x.com", "acc-old")


@pytest.mark.asyncio
async def test_an_account_on_a_later_page_than_a_new_one_with_its_address_keeps_it(world) -> None:
    """The account an address had is listed on a later page than a new account with that address: no change of hands."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-a")])
    directory.calls.clear()
    await _pages(directory, accounts, "r1", [_user("dave@x.com", "acc-b")], [_user("dave@x.com", "acc-a")])
    async with grant_fence().shared():
        pass
    await _pages(directory, accounts, "r2", [_user("dave@x.com", "acc-b")], [_user("dave@x.com", "acc-a")])
    async with grant_fence().shared():
        pass
    assert [c for c in directory.calls if c[0] == "remove"] == []
    await accounts.ensure_loaded()
    assert accounts.admits("dave@x.com", "acc-a") and accounts.admits("dave@x.com", "acc-b")


@pytest.mark.asyncio
async def test_a_listing_left_open_is_judged_when_the_next_run_lists(world) -> None:
    """No grant written after the listing: the next run's listing judges it first, with the earlier run's accounts."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-old")])
    directory.calls.clear()
    await _pages(directory, accounts, "r1", [_user("dave@x.com", "acc-b")])
    await _pages(directory, accounts, "r2", [_user("bo@x.com", "acc-bo")])
    assert [c for c in directory.calls if c[0] == "remove"] == [("remove", "dave@x.com")]


@pytest.mark.asyncio
async def test_a_listing_left_open_is_judged_only_under_its_own_org() -> None:
    """A grant write bound to another org does not judge this org's open listing; one bound to its own org does."""
    directory, config = _Directory(), _Config()
    directory.processor.org_id = "org-a"
    accounts = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await _admit(directory, accounts, [_user("dave@x.com", "acc-old")])
    directory.calls.clear()
    await _pages(directory, accounts, "r1", [_user("dave@x.com", "acc-b")])

    with for_org("org-b", job="test"):
        async with grant_fence().shared():
            pass
    assert [c for c in directory.calls if c[0] == "remove"] == [], "another org's write leaves it open"

    with for_org("org-a", job="test"):
        async with grant_fence().shared():
            pass
    assert [c for c in directory.calls if c[0] == "remove"] == [("remove", "dave@x.com")]


def _sync_point(directory: _Directory, connector_id: str = CONNECTOR) -> SyncPoint:
    tx = MagicMock(update_sync_point=AsyncMock(side_effect=lambda *_: directory.calls.append(("sync point",))))
    provider = MagicMock()
    provider.transaction.return_value.__aenter__ = AsyncMock(return_value=tx)
    provider.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    return SyncPoint(connector_id, "o1", SyncDataPointType.USERS, provider)


async def _grant_write() -> None:
    async with grant_fence().shared():
        pass


@pytest.mark.asyncio
async def test_a_sync_point_saved_between_pages_keeps_an_account_on_the_later_page(world) -> None:
    """The connector saves its user sync point after page 1; the address's account is on page 2: no change of hands."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-a")])
    directory.calls.clear()
    token = set_run_sync_id("r1")
    try:
        await _admit(directory, accounts, [_user("dave@x.com", "acc-b")])
        await _sync_point(directory).update_sync_point("users", {"page": 1})
        await _admit(directory, accounts, [_user("dave@x.com", "acc-a")])
    finally:
        reset_run_sync_id(token)
    await _grant_write()

    assert [c for c in directory.calls if c[0] == "remove"] == []
    await accounts.ensure_loaded()
    assert accounts.admits("dave@x.com", "acc-a") and accounts.admits("dave@x.com", "acc-b")


@pytest.mark.asyncio
async def test_a_listing_left_open_survives_a_restart_after_its_sync_point(world) -> None:
    """The sync point moves past the listing and the process stops before any grant write. The next process's incremental
    listing, which does not name the earlier account, judges nothing: it may simply not have listed it. The next full
    listing without it takes the earlier account's grants, once."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-old")])
    directory.calls.clear()
    await _pages(directory, accounts, "r1", [_user("dave@x.com", "acc-b")])
    await _sync_point(directory, "another-connector").update_sync_point("users", {"cursor": "1"})
    await _sync_point(directory).update_sync_point("users", {"cursor": "2"})
    assert [c for c in directory.calls if c[0] == "remove"] == [], "saved, not judged, at the sync point"
    grant_fence().unsettled.discard(accounts)   # the process stops: what it held in memory is gone

    restarted = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await _pages(directory, restarted, "r2", [_user("bo@x.com", "acc-bo")], full=False)
    await _grant_write()
    assert [c for c in directory.calls if c[0] == "remove"] == [], "an incremental listing judges nothing it left out"
    assert _saved(config)["open"] == {"dave@x.com": ["acc-b"]}, "still open, for a full listing"

    again = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await _pages(directory, again, "r3", [_user("bo@x.com", "acc-bo")], [_user("dave@x.com", "acc-b")])
    await _grant_write()

    assert [c for c in directory.calls if c[0] == "remove"] == [("remove", "dave@x.com")]
    assert _saved(config)["reused"]["dave@x.com"] == "acc-b"
    assert not _saved(config).get("open"), "judged: nothing left open"


@pytest.mark.asyncio
async def test_an_incremental_listing_judges_at_once_an_account_the_source_reports_deleted(world) -> None:
    """Positive evidence needs no full listing: the source lists the earlier account among its deleted ones, so a new
    account with the address takes it over at once, as before."""
    directory, accounts, _ = world
    directory.link([_user("dave@x.com", "acc-a")])          # linked before this state was kept
    directory.deleted["dave@x.com"] = "acc-a"                # the source still lists it among its deleted accounts
    directory.calls.clear()
    await _pages(directory, accounts, "r1", [_user("dave@x.com", "acc-b")], full=False)
    await _grant_write()

    assert [c for c in directory.calls if c[0] == "remove"] == [("remove", "dave@x.com")]


@pytest.mark.asyncio
async def test_an_incremental_listing_judges_at_once_an_account_that_was_withdrawn(world) -> None:
    """The connector withdrew the earlier account (its link is gone): a new account with the address takes it over at
    once, whatever the listing."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-a")])
    gone = _user("dave@x.com", "acc-a").model_copy(update={"id": "node-dave@x.com"})
    await accounts.note_withdrawn([gone])        # what withdraw_app_user_access does first
    _withdraw(directory, "acc-a")
    directory.calls.clear()
    await _pages(directory, accounts, "r1", [_user("dave@x.com", "acc-b")], full=False)
    await _grant_write()

    assert [c for c in directory.calls if c[0] == "remove"] == [("remove", "dave@x.com")]


@pytest.mark.asyncio
async def test_an_incremental_listing_never_judges_an_account_it_did_not_list(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-a")])
    directory.calls.clear()
    await _pages(directory, accounts, "r1", [_user("dave@x.com", "acc-b")], full=False)
    await _grant_write()
    await _pages(directory, accounts, "r2", [_user("bo@x.com", "acc-bo")], full=False)
    await _grant_write()

    assert [c for c in directory.calls if c[0] == "remove"] == []
    assert _saved(config)["open"] == {"dave@x.com": ["acc-b"]}
    await accounts.ensure_loaded()
    assert accounts.admits("dave@x.com", "acc-a"), "the earlier account keeps its grants until a full listing"


@pytest.mark.asyncio
async def test_a_listing_resumed_after_a_restart_keeps_an_account_it_lists(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("dave@x.com", "acc-a")])
    directory.calls.clear()
    await _pages(directory, accounts, "r1", [_user("dave@x.com", "acc-b")])
    await _sync_point(directory).update_sync_point("users", {"cursor": "1"})

    grant_fence().unsettled.discard(accounts)   # the process stops
    restarted = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await _pages(directory, restarted, "r2", [_user("dave@x.com", "acc-a")])
    await _grant_write()

    assert [c for c in directory.calls if c[0] == "remove"] == []


@pytest.mark.asyncio
async def test_a_restored_account_keeps_its_grants(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "ana-oid")])
    _withdraw(directory, "ana-oid")

    await _admit(directory, accounts, [_user("ana@x.com", "ana-oid")])

    assert ("remove", "ana@x.com") not in directory.calls
    assert accounts.may_grant("ana@x.com", "ana-oid") and accounts.may_grant("ana@x.com", None)


@pytest.mark.asyncio
async def test_a_grant_reaches_only_the_account_that_holds_the_address_now(world) -> None:
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    await accounts.ensure_loaded()

    assert accounts.may_grant("ANA@x.com", "new-oid")
    assert not accounts.may_grant("ana@x.com", "old-oid")       # a grant to the deleted account
    assert not accounts.may_grant("ana@x.com", None)            # names no account: old or new cannot be told
    assert accounts.may_grant("guest@elsewhere.com", "ext-1")   # not in the directory: as before
    assert accounts.may_grant("bo@x.com", None)


@pytest.mark.asyncio
async def test_the_first_run_looks_nobody_up_and_notes_who_holds_each_address(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "a"), _user("bo@x.com", "b")])
    directory.processor.get_user_by_email.assert_not_awaited()
    directory.processor.remove_user_access_to_connector.assert_not_awaited()
    assert _saved(config) == {"reused": {}, "linked": {"ana@x.com": "a", "bo@x.com": "b"}}


@pytest.mark.asyncio
async def test_a_run_that_changes_nothing_looks_nobody_up_and_saves_nothing(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "a"), _user("bo@x.com", "b")])
    directory.processor.get_user_by_email.reset_mock()
    config.set_config = AsyncMock(side_effect=AssertionError("nothing changed, nothing saved"))
    await _admit(directory, accounts, [_user("ana@x.com", "a"), _user("bo@x.com", "b")])
    directory.processor.get_user_by_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_address_whose_stored_link_already_names_the_new_account_still_loses_the_old_grants(world) -> None:
    """The link was rewritten to the new id outside this check (an earlier release, another writer): the id this
    connector last linked the address to tells the change of hands, not the link."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])
    directory.links["node-ana@x.com"] = "new-oid"
    directory.calls.clear()

    await _admit(directory, accounts, [_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])

    assert directory.calls[0] == ("remove", "ana@x.com")
    assert _saved(config)["reused"] == {"ana@x.com": "new-oid"}
    assert not accounts.may_grant("ana@x.com", "old-oid") and accounts.may_grant("ana@x.com", "new-oid")


@pytest.mark.asyncio
async def test_a_withdrawn_account_whose_address_was_relinked_to_a_new_account_outside_the_check_is_caught(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])
    _withdraw(directory, "old-oid")
    directory.links["node-ana@x.com"] = "new-oid"            # linked again, as the new account, without the check
    directory.calls.clear()

    await _admit(directory, accounts, [_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])

    assert directory.calls[0] == ("remove", "ana@x.com")
    assert _saved(config)["reused"] == {"ana@x.com": "new-oid"}


@pytest.mark.asyncio
async def test_after_a_restart_a_grant_naming_another_account_than_the_one_linked_is_not_written(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "ana-oid")])
    again = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))   # a new process
    await again.ensure_loaded()
    assert again.may_grant("ana@x.com", "ana-oid")
    assert not again.may_grant("ana@x.com", "someone-else")


@pytest.mark.asyncio
async def test_a_stand_in_creator_id_is_not_an_account(world) -> None:
    """connector_service links a connector's creator as ``creator_<id>``: the real account id replacing it, or the
    other way round, is no change of hands."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "creator_u1"), _user("bo@x.com", "b")])
    await _admit(directory, accounts, [_user("ana@x.com", "acc-1"), _user("bo@x.com", "b")])
    await _admit(directory, accounts, [_user("ana@x.com", "creator_u1")])
    directory.processor.remove_user_access_to_connector.assert_not_awaited()
    assert accounts.may_grant("ana@x.com", None)


@pytest.mark.asyncio
async def test_a_failed_read_links_nobody(world) -> None:
    directory, accounts, _ = world
    directory.processor.get_app_user_links = AsyncMock(side_effect=RuntimeError("db down"))
    assert await accounts.before_link([_user("ana@x.com", "a")]) is False


@pytest.mark.asyncio
async def test_a_failed_grant_removal_links_nobody(world) -> None:
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    directory.processor.remove_user_access_to_connector = AsyncMock(side_effect=RuntimeError("db down"))
    directory.calls.clear()
    with pytest.raises(RuntimeError):
        await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    assert directory.calls == []
    assert directory.links == {"node-ana@x.com": "old-oid"}


@pytest.mark.asyncio
async def test_what_it_knows_outlives_a_full_resync(world) -> None:
    """A full resync deletes the sync points and reads every grant again by address; the state is not one of them."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    again = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))   # a new process
    assert not again.may_grant("ana@x.com", "new-oid")          # nothing is judged before the state is read
    await again.ensure_loaded()
    assert again.reused == {"ana@x.com": "new-oid"}
    assert again.may_grant("ana@x.com", "new-oid")
    assert not again.may_grant("ana@x.com", None) and not again.may_grant("ana@x.com", "old-oid")


@pytest.mark.asyncio
async def test_a_state_that_cannot_be_saved_links_nobody(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    config.set_config = AsyncMock(return_value=False)     # the real service answers False, it does not raise
    directory.calls.clear()
    with pytest.raises(RuntimeError):
        await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    assert ("link", ["new-oid"]) not in directory.calls


@pytest.mark.asyncio
async def test_a_state_that_cannot_be_read_raises() -> None:
    config = MagicMock(get_config=AsyncMock(side_effect=RuntimeError("kv down")))
    accounts = SourceAccounts(MagicMock(), CONNECTOR, config, logging.getLogger("t"))
    with pytest.raises(RuntimeError):
        await accounts.ensure_loaded()
    assert not accounts.may_grant("bo@x.com", "b")


# ---- the processor: every connector whose users are source accounts goes through it ----------------------------


def _processor(config: _Config) -> tuple[DataSourceEntitiesProcessor, MagicMock]:
    tx = MagicMock()
    tx.batch_upsert_app_users = AsyncMock()
    provider = MagicMock()
    provider.transaction.return_value.__aenter__ = AsyncMock(return_value=tx)
    provider.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    processor = DataSourceEntitiesProcessor(logging.getLogger("t"), provider, config)
    processor.org_id = "o1"
    return processor, tx


@pytest.mark.asyncio
async def test_a_change_of_hands_removes_the_grants_of_every_user_with_the_address() -> None:
    """Two PipesHub users whose addresses differ only in case: a grant naming the address may have reached either, so
    both lose the connector's grants, each once."""
    processor, tx = _processor(_Config())
    processor.skips_permission_writes = AsyncMock(return_value=False)
    tx.get_user_by_email = AsyncMock(return_value=SimpleNamespace(id="u-dave"))
    tx.remove_user_access_to_connector = AsyncMock(return_value=2)

    assert await processor.remove_user_access_to_connector(CONNECTOR, "dave@x.com", also=["u-twin", "u-dave"]) == 4
    assert [c.args for c in tx.remove_user_access_to_connector.await_args_list] == [(CONNECTOR, "u-dave"), (CONNECTOR, "u-twin")]


@pytest.mark.asyncio
async def test_a_removal_that_fails_after_another_committed_still_drops_the_access_lists() -> None:
    """The first user's removal may have committed on its own when the second fails: the access lists go anyway."""
    processor, tx = _processor(_Config())
    processor.skips_permission_writes = AsyncMock(return_value=False)
    processor._access_changed = AsyncMock()
    tx.get_user_by_email = AsyncMock(return_value=SimpleNamespace(id="u-dave"))
    tx.remove_user_access_to_connector = AsyncMock(side_effect=[2, RuntimeError("store down")])

    with pytest.raises(RuntimeError):
        await processor.remove_user_access_to_connector(CONNECTOR, "dave@x.com", also=["u-twin"])

    processor._access_changed.assert_awaited_once_with({CONNECTOR})


@pytest.mark.asyncio
async def test_linking_a_source_account_checks_who_held_its_address_first() -> None:
    config = _Config()
    processor, tx = _processor(config)
    processor.get_app_user_links = AsyncMock(return_value=[SimpleNamespace(id="u-ana", source_user_id="old", email="ana@x.com")])
    processor.remove_user_access_to_connector = AsyncMock(return_value=2)

    await processor.on_new_app_users([_user("ana@x.com", "new")])

    processor.remove_user_access_to_connector.assert_awaited_once_with(CONNECTOR, "ana@x.com", also=["u-ana"])
    tx.batch_upsert_app_users.assert_awaited_once()
    assert processor.source_accounts(CONNECTOR).reused == {"ana@x.com": "new"}


@pytest.mark.asyncio
async def test_a_connector_that_links_pipeshub_users_is_not_checked() -> None:
    config = _Config()
    processor, tx = _processor(config)
    processor.get_app_user_links = AsyncMock(side_effect=AssertionError("not read"))

    await processor.on_new_app_users([_user("ana@x.com", "u-ana", Connectors.S3)])

    tx.batch_upsert_app_users.assert_awaited_once()


@pytest.mark.asyncio
async def test_accounts_reported_unusable_are_withdrawn_and_a_failure_does_not_raise() -> None:
    """Only the stored links whose account the source reported unusable go; a failed read is logged, not raised, so
    the rewrites after it still run."""
    processor, _ = _processor(_Config())
    links = [SimpleNamespace(id=f"n-{s}", source_user_id=s, email=f"{s}@x.com") for s in ("a", "b", "c")]
    processor.get_app_user_links = AsyncMock(return_value=links)
    processor.withdraw_app_user_access = AsyncMock()

    await processor.withdraw_reported_unusable(CONNECTOR, {"b", "z"})

    processor.withdraw_app_user_access.assert_awaited_once_with(CONNECTOR, [links[1]])
    processor.get_app_user_links = AsyncMock(side_effect=RuntimeError("db down"))
    await processor.withdraw_reported_unusable(CONNECTOR, {"b"})
    processor.withdraw_app_user_access.reset_mock()
    await processor.withdraw_reported_unusable(CONNECTOR, set())
    processor.withdraw_app_user_access.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_second_admission_for_an_address_waits_for_the_first_ones_link_write() -> None:
    """A is admitted and its link write is slow; B, listed for the same address meanwhile, must be admitted after that
    write, or A's late write leaves the stored link naming A while the saved holder is B."""
    processor, tx = _processor(_Config())
    links: dict[str, str] = {}
    processor.get_app_user_links = AsyncMock(side_effect=lambda _c: [
        SimpleNamespace(id="u-ana", source_user_id=sid, email="ana@x.com") for sid in links.values()])
    processor.remove_user_access_to_connector = AsyncMock(return_value=0)
    a_writing, release, order = asyncio.Event(), asyncio.Event(), []

    async def upsert(users: list, org_id: str) -> None:
        sid = users[0].source_user_id
        if sid == "a":
            a_writing.set()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(release.wait(), 0.2)
        links["ana@x.com"] = sid
        order.append(sid)

    tx.batch_upsert_app_users = AsyncMock(side_effect=upsert)

    async def b() -> None:
        await a_writing.wait()
        task = asyncio.ensure_future(processor.on_new_app_users([_user("ana@x.com", "b")]))
        await asyncio.sleep(0.05)
        release.set()
        await task

    await asyncio.gather(processor.on_new_app_users([_user("ana@x.com", "a")]), b())

    assert order == ["a", "b"]
    assert links["ana@x.com"] == "b"


@pytest.mark.asyncio
async def test_linking_waits_when_the_stored_links_cannot_be_read() -> None:
    """Nobody is linked, and the call fails: a caller that took it as done would move its checkpoint past users
    it never linked, and an unchanged user is not listed again."""
    processor, tx = _processor(_Config())
    processor.get_app_user_links = AsyncMock(side_effect=RuntimeError("db down"))

    with pytest.raises(RuntimeError, match="could not be read"):
        await processor.on_new_app_users([_user("ana@x.com", "a")])

    tx.batch_upsert_app_users.assert_not_awaited()


def _grant(email: str, sid: str | None) -> Permission:
    return Permission(email=email, external_id=sid, type=PermissionType.READ, entity_type=EntityType.USER)


async def _granted(processor: DataSourceEntitiesProcessor, *permissions: Permission) -> list[str]:
    tx = MagicMock()
    tx.get_user_by_email = AsyncMock(side_effect=lambda e, **_: SimpleNamespace(id=f"u-{e.split('@')[0]}"))
    tx.get_person_by_email = AsyncMock(return_value=None)
    tx.upsert_person_by_email = AsyncMock(side_effect=AssertionError("no Person stands in"))
    record = SimpleNamespace(id="r1", connector_id=CONNECTOR, connector_name=Connectors.JIRA)
    edges = await processor._record_permission_edges(record, list(permissions), tx)
    return [e["from_id"] for e in edges]


@pytest.mark.asyncio
async def test_a_grant_to_a_reused_address_is_written_only_for_the_account_that_holds_it() -> None:
    config = _Config()
    config.saved[source_accounts_key(CONNECTOR, _bucket("ana@x.com"))] = {"linked": {}, "reused": {"ana@x.com": "new"}}
    processor, _ = _processor(config)

    assert await _granted(processor, _grant("ana@x.com", "new")) == ["u-ana"]      # the current account, by id
    assert await _granted(processor, _grant("ana@x.com", "old")) == []             # the earlier account
    assert await _granted(processor, _grant("Ana@x.com", None)) == []              # only the address: fails closed
    assert await _granted(processor, _grant("bo@x.com", None)) == ["u-bo"]         # not re-used: as before


@pytest.mark.asyncio
async def test_a_state_saved_before_holders_were_kept_fails_closed_for_its_addresses() -> None:
    config = _Config()
    config.saved[source_accounts_key(CONNECTOR)] = {"withdrawn": {}, "reused": ["ana@x.com"]}
    processor, _ = _processor(config)
    assert await _granted(processor, _grant("ana@x.com", "new")) == []
    assert await _granted(processor, _grant("bo@x.com", None)) == ["u-bo"]


@pytest.mark.asyncio
async def test_grants_are_not_written_while_the_state_cannot_be_read() -> None:
    config = MagicMock(get_config=AsyncMock(side_effect=RuntimeError("kv down")))
    processor, _ = _processor(config)
    with pytest.raises(RuntimeError):
        await _granted(processor, _grant("bo@x.com", None))


@pytest.mark.asyncio
async def test_a_large_directory_never_writes_a_large_value_and_one_change_rewrites_one_bucket(world) -> None:
    directory, accounts, config = world
    people = [_user(f"person{i}@x.com", f"acc-{i}") for i in range(50_000)]
    await _admit(directory, accounts, people)
    biggest = max(len(json.dumps(v)) for k, v in config.saved.items() if k.startswith(source_accounts_key(CONNECTOR)))
    assert biggest < 32_000, biggest

    writes: list[str] = []
    real_set = config.set_config

    async def counting(key: str, value: object, **kw: object) -> bool:
        writes.append(key)
        return await real_set(key, value, **kw)

    config.set_config = counting
    people[123] = _user("person123@x.com", "acc-123-new")
    await _admit(directory, accounts, people)
    marker = source_accounts_key(CONNECTOR)
    assert writes == [marker, source_accounts_key(CONNECTOR, _bucket("person123@x.com")), marker]
    assert len(json.dumps(config.saved[source_accounts_key(CONNECTOR)])) < 100     # the marker: a version bump
    assert accounts.reused == {"person123@x.com": "acc-123-new"}


@pytest.mark.asyncio
async def test_an_account_withdrawn_before_it_was_ever_listed_again_is_compared_from_the_stored_links(world) -> None:
    """Linked by an earlier version (no state yet), withdrawn before any listing names it: the first run notes the
    account every stored link names, so a new account on the address is still caught."""
    directory, accounts, config = world
    directory.link([_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])     # linked before this state
    await _admit(directory, accounts, [_user("bo@x.com", "bo-oid")])                  # ana is not listed any more
    _withdraw(directory, "old-oid")
    directory.calls.clear()

    await _admit(directory, accounts, [_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])

    assert directory.calls[0] == ("remove", "ana@x.com")


@pytest.mark.asyncio
async def test_a_run_whose_links_cannot_be_read_writes_no_grant_until_one_can(world) -> None:
    """An earlier run's listing must not vouch for a source id while this run could not check the links."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "a")])
    await accounts.ensure_loaded()
    assert accounts.may_grant("ana@x.com", "a")
    working = directory.processor.get_app_user_links
    directory.processor.get_app_user_links = AsyncMock(side_effect=RuntimeError("db down"))
    await _admit(directory, accounts, [_user("ana@x.com", "b")])
    assert not accounts.may_grant("ana@x.com", "a") and not accounts.may_grant("ana@x.com", "b")
    with pytest.raises(RuntimeError):
        await accounts.ensure_loaded(["ana@x.com"])     # the grant writers stop: nothing is rewritten this run
    directory.processor.get_app_user_links = working
    await _admit(directory, accounts, [_user("ana@x.com", "a")])
    await accounts.ensure_loaded(["ana@x.com"])
    assert accounts.may_grant("ana@x.com", "a")


@pytest.mark.asyncio
async def test_an_account_renamed_onto_a_deleted_accounts_address_is_compared_by_address(world) -> None:
    """B moves from bo@ to ana@ after A (ana@) was deleted. B's id is linked already, to bo@'s user, which says nothing
    about ana@: ana@ was last linked to A."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "a"), _user("bo@x.com", "b")])
    _withdraw(directory, "a")
    directory.calls.clear()

    await _admit(directory, accounts, [_user("ana@x.com", "b")])

    assert directory.calls[0] == ("remove", "ana@x.com")
    assert _saved(config)["reused"] == {"ana@x.com": "b"}
    assert not accounts.may_grant("ana@x.com", "a") and not accounts.may_grant("ana@x.com", None)


@pytest.mark.asyncio
async def test_an_address_an_earlier_version_already_linked_to_its_new_account_is_found_in_deleted_users(world) -> None:
    """The stored link already names the new id (written before this state was kept) and nothing is saved; the
    source still lists the deleted account with the address under the old id."""
    directory, accounts, config = world
    directory.nodes["ana@x.com"] = "node-ana@x.com"
    directory.links["node-ana@x.com"] = "new-oid"
    directory.deleted = {"ana@x.com": "old-oid"}

    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])

    assert directory.calls[0] == ("remove", "ana@x.com")
    assert _saved(config)["reused"] == {"ana@x.com": "new-oid"}
    marker = config.saved[source_accounts_key(CONNECTOR)]
    assert marker["seeded"] is True and marker["deletedChecked"] is True and marker["version"]
    assert not accounts.may_grant("ana@x.com", "old-oid") and not accounts.may_grant("ana@x.com", None)
    assert accounts.may_grant("ana@x.com", "new-oid")
    directory.calls.clear()
    directory.deleted = {"ana@x.com": "old-oid"}
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])      # read once: no second removal
    assert ("remove", "ana@x.com") not in directory.calls


@pytest.mark.asyncio
async def test_deleted_users_that_cannot_be_read_are_read_again_next_run(world) -> None:
    directory, accounts, config = world
    directory.nodes["ana@x.com"] = "node-ana@x.com"
    directory.links["node-ana@x.com"] = "new-oid"
    accounts.deleted_users = AsyncMock(side_effect=RuntimeError("403"))
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    assert config.saved[source_accounts_key(CONNECTOR)]["deletedChecked"] is False
    accounts.deleted_users = AsyncMock(return_value={"ana@x.com": "old-oid"})
    directory.calls.clear()
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    assert directory.calls[0] == ("remove", "ana@x.com")


@pytest.mark.asyncio
async def test_a_restored_account_whose_link_write_failed_keeps_its_grants_next_run(world) -> None:
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "a")])
    _withdraw(directory, "a")
    assert await accounts.before_link([_user("ana@x.com", "a")])        # compared, then the link write fails
    directory.calls.clear()
    await _admit(directory, accounts, [_user("ana@x.com", "a")])
    assert ("remove", "ana@x.com") not in directory.calls


@pytest.mark.asyncio
async def test_a_saved_state_that_is_not_a_mapping_is_refused(world) -> None:
    directory, accounts, config = world
    config.saved[source_accounts_key(CONNECTOR)] = ["ana@x.com"]
    assert await accounts.before_link([_user("ana@x.com", "a")]) is False
    with pytest.raises(RuntimeError):
        await accounts.ensure_loaded()


@pytest.mark.asyncio
async def test_while_deleted_users_cannot_be_read_no_grant_naming_no_account_is_written(world) -> None:
    """An address whose link names the listed id may still be one an earlier version moved to a new account; until the
    deleted accounts are read, a grant that names no account (a SharePoint principal) waits, in every instance."""
    directory, accounts, config = world
    directory.nodes["ana@x.com"] = "node-ana@x.com"
    directory.links["node-ana@x.com"] = "new-oid"
    accounts.deleted_users = AsyncMock(side_effect=RuntimeError("503"))
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    await accounts.ensure_loaded()
    assert not accounts.may_grant("ana@x.com", None) and accounts.may_grant("ana@x.com", "new-oid")

    worker = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))     # a reindex worker
    await worker.ensure_loaded()
    assert not worker.may_grant("ana@x.com", None)

    accounts.deleted_users = AsyncMock(return_value={})
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    assert accounts.may_grant("ana@x.com", None)


@pytest.mark.asyncio
async def test_deleted_evidence_waits_for_the_listing_that_shows_its_address(world) -> None:
    """The deleted accounts are read once; an address absent from that run's listing keeps its evidence until a later
    listing shows it."""
    directory, accounts, config = world
    directory.nodes["ana@x.com"] = "node-ana@x.com"
    directory.links["node-ana@x.com"] = "new-oid"
    directory.deleted = {"ana@x.com": "old-oid"}
    await _admit(directory, accounts, [_user("bo@x.com", "bo-oid")])                 # ana@ is not in this listing
    assert config.saved[source_accounts_key(CONNECTOR, _bucket("ana@x.com"))]["deleted"] == {"ana@x.com": "old-oid"}
    directory.deleted = {}
    directory.calls.clear()

    await _admit(directory, accounts, [_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])

    assert directory.calls[0] == ("remove", "ana@x.com")
    assert "deleted" not in config.saved[source_accounts_key(CONNECTOR, _bucket("ana@x.com"))]
    assert _saved(config)["reused"] == {"ana@x.com": "new-oid"}


@pytest.mark.asyncio
async def test_a_withdrawn_account_is_remembered_by_address_across_a_user_merge(world) -> None:
    """A verified sign-in merges the synced user into the login user (another id): the address still remembers the
    withdrawn account."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    _withdraw(directory, "old-oid")
    directory.nodes["ana@x.com"] = "login-user"                        # the merge: the synced user is gone
    directory.calls.clear()

    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])

    assert directory.calls[0] == ("remove", "ana@x.com")


@pytest.mark.asyncio
async def test_a_state_another_instance_changed_is_read_again_before_a_later_grant(world, monkeypatch) -> None:
    """A reindex worker loaded the state; a sync elsewhere admits a new account for ana@; the worker's next decision,
    once its copy is older than STATE_MAX_AGE_SECONDS, reads the change (and only a change)."""
    from app.connectors.core.base.data_processor import source_accounts as module

    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    worker = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    now = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    await worker.ensure_loaded()
    assert worker.may_grant("ana@x.com", "old-oid")
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])        # another instance re-links ana@
    await worker.ensure_loaded()
    assert worker.may_grant("ana@x.com", "old-oid")                           # still within the trusted window
    now[0] += module.STATE_MAX_AGE_SECONDS + 1
    await worker.ensure_loaded()
    assert not worker.may_grant("ana@x.com", "old-oid") and worker.may_grant("ana@x.com", "new-oid")


@pytest.mark.asyncio
async def test_recheck_reads_the_state_again_and_drops_refused_user_grants(world) -> None:
    """A batch judged before an admission is checked again just before it is written."""
    directory, accounts, config = world
    worker = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await worker.ensure_loaded()
    grants = [Permission(external_id="old-oid", email="ana@x.com", type=PermissionType.READ, entity_type=EntityType.USER),
              Permission(external_id="g-1", email=None, type=PermissionType.READ, entity_type=EntityType.GROUP),
              Permission(external_id="bo-oid", email="bo@x.com", type=PermissionType.READ, entity_type=EntityType.USER)]
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])         # admitted while the batch was read
    assert [p.external_id for p in await worker.recheck(grants)] == ["g-1", "bo-oid"]


@pytest.mark.asyncio
async def test_concurrent_user_syncs_of_one_connector_keep_every_address_they_link(world) -> None:
    """Two listings of one connector at once (users read in parallel): the second runs while the first is still
    saving a bucket both addresses fall in. Neither save may drop the other's entry."""
    directory, accounts, config = world
    first = "a0@x.com"
    second = next(f"a{i}@x.com" for i in range(1, 10_000) if _bucket(f"a{i}@x.com") == _bucket(first))
    bucket_key = source_accounts_key(CONNECTOR, _bucket(first))
    real_set = config.set_config
    saving, second_done = asyncio.Event(), asyncio.Event()

    async def slow_set(key: str, value: object, **kw: object) -> bool:
        if key == bucket_key and not saving.is_set():
            saving.set()       # the first save is under way; let the other listing run now (bounded, not a deadlock)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(second_done.wait(), 0.2)
        return await real_set(key, value, **kw)

    async def second_listing() -> None:
        await saving.wait()
        await accounts.before_link([_user(second, "acc-2")])
        second_done.set()

    config.set_config = slow_set
    await asyncio.gather(accounts.before_link([_user(first, "acc-1")]), second_listing())

    assert _saved(config)["linked"] == {first: "acc-1", second: "acc-2"}


@pytest.mark.asyncio
async def test_the_link_write_runs_after_the_check_under_the_same_lock_and_not_after_a_failed_read(world) -> None:
    directory, accounts, _ = world
    held = []

    async def link() -> None:
        held.append(accounts.lock.locked())

    assert await accounts.before_link([_user("ana@x.com", "a")], write=link)
    assert held == [True], "the SourceAccount write is serialized with the connector's other listings"
    directory.processor.get_app_user_links = AsyncMock(side_effect=RuntimeError("db down"))
    assert await accounts.before_link([_user("ana@x.com", "a")], write=link) is False
    assert held == [True], "nobody is linked when the stored links could not be read"




@pytest.mark.asyncio
async def test_two_processes_saving_one_bucket_keep_both_addresses(world) -> None:
    """Two processes (no shared lock) link addresses in one bucket at once: the later save finds the bucket changed,
    reads it again and keeps the other process's entry."""
    directory, accounts, config = world
    other = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))     # another replica
    first = "a0@x.com"
    second = next(f"a{i}@x.com" for i in range(1, 10_000) if _bucket(f"a{i}@x.com") == _bucket(first))
    bucket_key = source_accounts_key(CONNECTOR, _bucket(first))
    real_cas = config.compare_and_set_config
    saving, second_done = asyncio.Event(), asyncio.Event()

    async def slow_cas(key: str, expected: object, new: object) -> bool:
        if key == bucket_key and not saving.is_set():
            saving.set()       # the first replica read the bucket and is about to save it
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(second_done.wait(), 0.2)
        return await real_cas(key, expected, new)

    async def second_replica() -> None:
        await saving.wait()
        await other.before_link([_user(second, "acc-2")])
        second_done.set()

    config.compare_and_set_config = slow_cas
    await asyncio.gather(accounts.before_link([_user(first, "acc-1")]), second_replica())

    assert _saved(config)["linked"] == {first: "acc-1", second: "acc-2"}


async def _withdraw_noted(directory: _Directory, accounts: SourceAccounts, sid: str) -> None:
    """``withdraw_app_user_access``: the account each withdrawn link names is noted first, then the link goes."""
    gone = [link for link in await directory.processor.get_app_user_links(CONNECTOR) if link.source_user_id == sid]
    await accounts.note_withdrawn(gone)
    _withdraw(directory, sid)


@pytest.mark.asyncio
async def test_a_withdrawal_before_any_listing_still_notes_the_account(world) -> None:
    """A run that withdraws before it lists anyone (an incremental user_delete, a listing with no active member):
    the account is noted at withdrawal, so a new account on the address later is still a change of hands."""
    directory, accounts, config = world
    directory.link([_user("ana@x.com", "old-oid")])         # linked by an earlier version, nothing noted yet
    await _withdraw_noted(directory, accounts, "old-oid")
    directory.calls.clear()

    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])

    assert directory.calls[0] == ("remove", "ana@x.com")
    assert _saved(config)["reused"] == {"ana@x.com": "new-oid"}


@pytest.mark.asyncio
async def test_a_withdrawal_before_the_first_listing_keeps_the_reused_addresses_an_earlier_version_saved(world) -> None:
    directory, accounts, config = world
    config.saved[source_accounts_key(CONNECTOR)] = {"reused": {"ana@x.com": "new-oid"}}    # one value, not seeded
    directory.link([_user("bo@x.com", "bo-oid")])
    await _withdraw_noted(directory, accounts, "bo-oid")

    worker = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))     # another process
    await worker.ensure_loaded()
    assert not worker.admits("ana@x.com", None) and worker.admits("ana@x.com", "new-oid")

    await _admit(directory, accounts, [_user("cy@x.com", "cy-oid")])                  # the first listing migrates it
    assert _saved(config)["reused"] == {"ana@x.com": "new-oid"}
    assert _saved(config)["linked"]["bo@x.com"] == "bo-oid"


@pytest.mark.asyncio
async def test_an_address_with_unreconciled_deleted_evidence_takes_only_its_linked_account(world) -> None:
    """Deleted accounts were read, but no listing has shown ana@ yet: a grant naming no account (a SharePoint
    principal) or the deleted account waits; one naming the account ana@ is linked to goes through."""
    directory, accounts, config = world
    directory.link([_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])
    directory.deleted = {"ana@x.com": "old-oid"}
    await _admit(directory, accounts, [_user("bo@x.com", "bo-oid")])                 # ana@ not in this listing

    worker = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))     # another process
    await worker.ensure_loaded()
    assert not worker.may_grant("ana@x.com", None) and not worker.may_grant("ana@x.com", "old-oid")
    assert worker.may_grant("ana@x.com", "new-oid") and worker.may_grant("bo@x.com", None)


@pytest.mark.asyncio
async def test_an_address_still_linked_to_its_deleted_account_takes_no_grant_until_listed_again(world) -> None:
    """The link and the deleted evidence name the same account (another listing read the deleted accounts before this
    address was listed again): its grants are refused, by the gate and by recheck, until a listing shows it, which
    clears the evidence for a restored account."""
    directory, accounts, config = world
    directory.link([_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])
    directory.deleted = {"ana@x.com": "old-oid"}
    await _admit(directory, accounts, [_user("bo@x.com", "bo-oid")])                 # ana@ not in this listing
    await accounts.ensure_loaded()
    assert not accounts.admits("ana@x.com", "old-oid")
    assert await accounts.recheck([_grant("ana@x.com", "old-oid")]) == []

    await _admit(directory, accounts, [_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])   # restored
    assert accounts.admits("ana@x.com", "old-oid")


@pytest.mark.asyncio
async def test_the_processor_gate_applies_the_deleted_evidence_too(world) -> None:
    """ana@ is linked to new-oid and the deleted accounts still list old-oid with it, with no re-used entry: a grant
    naming old-oid must not reach the PipesHub user linked to new-oid through the gate every connector's grants use."""
    directory, accounts, config = world
    directory.link([_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])
    directory.deleted = {"ana@x.com": "old-oid"}
    await _admit(directory, accounts, [_user("bo@x.com", "bo-oid")])                 # ana@ not in this listing
    processor = DataSourceEntitiesProcessor.__new__(DataSourceEntitiesProcessor)
    processor.logger = logging.getLogger("t")
    processor.source_accounts = lambda _connector_id: accounts

    assert not await processor._holds_address(CONNECTOR, "ana@x.com", "old-oid", "node-ana")
    assert not await processor._holds_address(CONNECTOR, "ana@x.com", None, "node-ana")
    assert await processor._holds_address(CONNECTOR, "ana@x.com", "new-oid", "node-ana")


@pytest.mark.asyncio
async def test_recheck_does_not_refuse_a_site_principal_id_at_an_address_nobody_else_held(world) -> None:
    """A SharePoint principal's grant carries its site user id, not the Entra object id: recheck refuses it only where
    the address passed to another account, not because the ids differ in kind."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "ana-oid"), _user("bo@x.com", "old-oid")])
    await _admit(directory, accounts, [_user("ana@x.com", "ana-oid"), _user("bo@x.com", "new-oid")])
    site = [Permission(external_id="17", email="ana@x.com", type=PermissionType.READ, entity_type=EntityType.USER),
            Permission(external_id="18", email="bo@x.com", type=PermissionType.READ, entity_type=EntityType.USER)]
    assert [p.external_id for p in await accounts.recheck(site)] == ["17"]


@pytest.mark.asyncio
async def test_a_replacement_whose_link_failed_is_reconciled_when_the_first_account_is_listed_again(world) -> None:
    """B was compared in (ana@ saved as re-used, held by B) but its link write failed; A is listed again: the saved
    holder follows the account listed now."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "a-oid")])
    assert await accounts.before_link([_user("ana@x.com", "b-oid")])      # the link write then fails
    await _admit(directory, accounts, [_user("ana@x.com", "a-oid")])
    await accounts.ensure_loaded()
    assert accounts.may_grant("ana@x.com", "a-oid") and not accounts.may_grant("ana@x.com", "b-oid")


@pytest.mark.asyncio
async def test_a_replica_with_nothing_to_change_never_writes_an_older_marker_version_back(world) -> None:
    """Replica B reads the marker; replica A then saves a change of hands and a new version; B reads the links and the
    bucket after A, so it has nothing to change, but it notes its first deleted-account read. It must keep A's version
    (other processes reload on it) and still record the flag."""
    directory, _, config = world
    accounts = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))   # replica A: no deleted read
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    replica_a_done = asyncio.Event()

    async def links_after_a(connector_id: str) -> list[SimpleNamespace]:
        await replica_a_done.wait()
        return await directory._links(connector_id)

    processor_b = MagicMock(get_app_user_links=AsyncMock(side_effect=links_after_a),
                            remove_user_access_to_connector=directory.processor.remove_user_access_to_connector)
    replica_b = SourceAccounts(processor_b, CONNECTOR, config, logging.getLogger("t"),
                               deleted_users=AsyncMock(return_value={}))

    async def replica_a() -> None:
        await asyncio.sleep(0)       # replica B has read the marker by now
        await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
        replica_a_done.set()

    await asyncio.gather(replica_b.before_link([_user("ana@x.com", "new-oid")]), replica_a())

    marker = config.saved[source_accounts_key(CONNECTOR)]
    assert marker["version"] == accounts._version, "replica A's version stands"
    assert marker["deletedChecked"] is True


def _other_bucket(email: str) -> str:
    return next(f"o{i}@x.com" for i in range(10_000) if _bucket(f"o{i}@x.com") != _bucket(email))


@pytest.mark.asyncio
async def test_a_newer_version_seen_while_rechecking_other_addresses_reloads_every_loaded_bucket(world) -> None:
    """Process P loaded ana's bucket; process Q gives ana to a new account; P's recheck of another address takes Q's
    version. P must still read ana's bucket again before judging a grant to her."""
    directory, p, config = world
    other = _other_bucket("ana@x.com")
    await _admit(directory, p, [_user("ana@x.com", "old-oid"), _user(other, "o-oid")])
    await p.ensure_loaded(["ana@x.com", other])
    assert p.may_grant("ana@x.com", "old-oid")
    q = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await _admit(directory, q, [_user("ana@x.com", "new-oid")])

    await p.recheck([_grant(other, "o-oid")])
    await p.ensure_loaded(["ana@x.com"])

    assert not p.may_grant("ana@x.com", "old-oid")


@pytest.mark.asyncio
async def test_a_failed_reload_after_a_newer_version_is_tried_again(world) -> None:
    """The newer version is taken, then the bucket read fails: the next check must read the bucket again rather than
    trust the copy loaded under the older version."""
    directory, p, config = world
    await _admit(directory, p, [_user("ana@x.com", "old-oid")])
    await p.ensure_loaded(["ana@x.com"])
    q = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await _admit(directory, q, [_user("ana@x.com", "new-oid")])
    real_get = config.get_config
    bucket_key = source_accounts_key(CONNECTOR, _bucket("ana@x.com"))

    async def bucket_down(key: str, *a: object, **kw: object) -> object:
        if key == bucket_key:
            raise ConnectionError("down")
        return await real_get(key, *a, **kw)

    config.get_config = bucket_down
    p.loaded_at = 0.0
    with pytest.raises(ConnectionError):
        await p.ensure_loaded(["ana@x.com"])
    config.get_config = real_get
    await p.ensure_loaded(["ana@x.com"])

    assert not p.may_grant("ana@x.com", "old-oid")


@pytest.mark.asyncio
async def test_a_change_of_hands_waits_for_a_grant_write_under_way_and_removes_after_it(world) -> None:
    """A write judged ana's grant for the old account and has not committed yet; the new account is admitted meanwhile.
    The removal must come after that write, or the old account's grant is committed onto the new holder's user."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    directory.calls.clear()
    judged, release = asyncio.Event(), asyncio.Event()

    async def write() -> None:
        async with grant_fence().shared():
            await accounts.ensure_loaded(["ana@x.com"])
            assert accounts.holds("ana@x.com", "old-oid")
            judged.set()
            await settle(release.wait())
            directory.calls.append(("write", "ana@x.com"))

    async def admit() -> None:
        await judged.wait()
        admission = asyncio.ensure_future(_admit(directory, accounts, [_user("ana@x.com", "new-oid")]))
        await asyncio.sleep(0.05)       # the admission has had every chance to remove first
        release.set()
        await admission

    await asyncio.gather(write(), admit())

    assert [c[0] for c in directory.calls] == ["write", "remove", "link"]


@pytest.mark.asyncio
async def test_a_listing_with_no_change_of_hands_does_not_wait_for_grant_writes(world) -> None:
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("ana@x.com", "ana-oid")])
    async with grant_fence().shared():
        await settle(_admit(directory, accounts, [_user("ana@x.com", "ana-oid")]))


@pytest.mark.asyncio
async def test_a_grant_write_waits_for_a_change_of_hands_under_way() -> None:
    fence, order = grant_fence(), []
    admitting = asyncio.Event()

    async def admission() -> None:
        async with fence.exclusive():
            admitting.set()
            await asyncio.sleep(0.05)
            order.append("admitted")

    async def write() -> None:
        await admitting.wait()
        async with fence.shared():
            order.append("write")

    await asyncio.gather(admission(), write())
    assert order == ["admitted", "write"]


@pytest.mark.asyncio
async def test_a_change_of_hands_waits_for_a_record_grant_added_on_its_own() -> None:
    """``add_permission_to_record`` (a single record's grants, outside a sync batch) judges and writes in one
    transaction: an admission must not remove the old account's grants between the two."""
    processor, _ = _processor(_Config())
    judged, order = asyncio.Event(), []

    async def handle(*_: object) -> None:
        judged.set()
        await asyncio.sleep(0.05)
        order.append("write")

    processor._handle_record_permissions = handle

    async def admission() -> None:
        await judged.wait()
        async with grant_fence().exclusive():
            order.append("admitted")

    await asyncio.gather(processor.add_permission_to_record(MagicMock(), [_grant("ana@x.com", None)]), admission())
    assert order == ["write", "admitted"]




def _stale_worker(directory: _Directory, config: _Config, monkeypatch) -> tuple[SourceAccounts, list[float]]:
    from app.connectors.core.base.data_processor import source_accounts as module

    now = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    return SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t")), now


@pytest.mark.asyncio
async def test_a_failed_refresh_keeps_the_changed_state_unread(world, monkeypatch) -> None:
    """The marker moved and the bucket read that follows it fails: the old copy must not pass a later check."""
    from app.connectors.core.base.data_processor import source_accounts as module

    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    worker, now = _stale_worker(directory, config, monkeypatch)
    await worker.ensure_loaded()
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    now[0] += module.STATE_MAX_AGE_SECONDS + 1
    real_get = config.get_config

    async def bucket_down(key: str, *a: object, **kw: object) -> object:
        if key != source_accounts_key(CONNECTOR):
            raise RuntimeError("kv down")
        return await real_get(key, *a, **kw)

    config.get_config = bucket_down
    with pytest.raises(RuntimeError):
        await worker.ensure_loaded()
    assert not worker.may_grant("ana@x.com", "old-oid")
    config.get_config = real_get
    now[0] += module.STATE_MAX_AGE_SECONDS + 1
    await worker.ensure_loaded()
    assert not worker.may_grant("ana@x.com", "old-oid") and worker.may_grant("ana@x.com", "new-oid")


@pytest.mark.asyncio
async def test_reading_one_bucket_under_a_newer_marker_does_not_vouch_for_the_others(world, monkeypatch) -> None:
    from app.connectors.core.base.data_processor import source_accounts as module

    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])
    worker, now = _stale_worker(directory, config, monkeypatch)
    await worker.ensure_loaded()
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])
    bo = Permission(external_id="bo-oid", email="bo@x.com", type=PermissionType.READ, entity_type=EntityType.USER)
    assert await worker.recheck([bo]) == [bo]             # reads bo@'s bucket only
    now[0] += module.STATE_MAX_AGE_SECONDS + 1
    await worker.ensure_loaded()
    assert not worker.may_grant("ana@x.com", "old-oid")


@pytest.mark.asyncio
async def test_linking_one_address_under_a_newer_marker_does_not_vouch_for_the_others(world, monkeypatch) -> None:
    from app.connectors.core.base.data_processor import source_accounts as module

    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])
    worker, now = _stale_worker(directory, config, monkeypatch)
    await worker.ensure_loaded()
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    await worker.before_link([_user("bo@x.com", "bo-oid")])       # reads bo@'s bucket only
    now[0] += module.STATE_MAX_AGE_SECONDS + 1
    await worker.ensure_loaded()
    assert not worker.may_grant("ana@x.com", "old-oid")


@pytest.mark.asyncio
async def test_a_marker_save_that_failed_after_the_bucket_save_is_published_by_the_retry(world, monkeypatch) -> None:
    """The bucket holds the new account but the marker save failed; the retry finds nothing left to change in the
    bucket and must still tell other instances to read it again."""
    from app.connectors.core.base.data_processor import source_accounts as module

    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    _withdraw(directory, "old-oid")
    worker, now = _stale_worker(directory, config, monkeypatch)
    await worker.ensure_loaded()
    real_set = config.set_config

    async def marker_down(key: str, value: object, **kw: object) -> bool:
        if key == source_accounts_key(CONNECTOR) and not value.get("saving"):
            return False
        return await real_set(key, value, **kw)

    config.set_config = marker_down
    with pytest.raises(RuntimeError):
        await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    config.set_config = real_set
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    assert not config.saved[source_accounts_key(CONNECTOR)].get("saving")
    now[0] += module.STATE_MAX_AGE_SECONDS + 1
    await worker.ensure_loaded()
    assert not worker.may_grant("ana@x.com", "old-oid") and worker.may_grant("ana@x.com", "new-oid")


@pytest.mark.asyncio
async def test_a_connector_that_never_saved_its_state_reads_as_empty(world) -> None:
    """A store answers None for a key never saved: the first run of a new connector loads nothing and admits its users."""
    directory, accounts, config = world
    assert config.saved == {}
    await accounts.ensure_loaded()
    assert accounts.loaded and accounts.reused == {}
    await _admit(directory, accounts, [_user("ana@x.com", "ana-oid")])
    assert directory.calls == [("link", ["ana-oid"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["marker", "bucket"])
async def test_a_key_that_holds_an_empty_mapping_is_saved_over(world, where) -> None:
    """The compare-and-set expects exactly what was read: a key holding ``{}`` is present, not absent, so expecting None
    never matched it and every save gave up as if another process kept changing the state."""
    directory, accounts, config = world
    key = source_accounts_key(CONNECTOR) if where == "marker" else source_accounts_key(CONNECTOR, _bucket("ana@x.com"))
    config.saved[key] = {}
    await _admit(directory, accounts, [_user("ana@x.com", "ana-oid")])
    assert directory.calls == [("link", ["ana-oid"])]
    assert config.saved[source_accounts_key(CONNECTOR)].get("version")
    assert _saved(config)["linked"] == {"ana@x.com": "ana-oid"}


@pytest.mark.asyncio
async def test_a_change_to_an_empty_marker_between_the_read_and_the_save_is_still_seen(world) -> None:
    directory, accounts, config = world
    key = source_accounts_key(CONNECTOR)
    config.saved[key] = {}
    real = config.compare_and_set_config
    answers: list[bool] = []

    async def other_writer_first(k: str, expected: object, new: object) -> bool:
        if k == key and not answers:
            config.saved[key] = {"seeded": True, "version": "theirs"}       # another replica saves after this run read {}
        swapped = await real(k, expected, new)
        if k == key:
            answers.append(swapped)
        return swapped
    config.compare_and_set_config = other_writer_first

    await _admit(directory, accounts, [_user("ana@x.com", "ana-oid")])
    assert answers[0] is False and answers[-1] is True
    assert config.saved[key]["version"] not in (None, "theirs")


@pytest.mark.asyncio
async def test_a_second_id_noted_for_the_new_holder_passes_its_grants_and_never_the_old_accounts(world) -> None:
    """Google Drive names a grantee by its permissionId, not the Directory id users are listed with."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid"), _user("bo@x.com", "bo-oid")])
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid"), _user("bo@x.com", "bo-oid")])

    await accounts.note_other_ids([
        ("Ana@x.com", "new-oid", "perm-new"),
        ("bo@x.com", "bo-oid", "perm-bo"),          # never re-used: nothing to keep
        ("ana@x.com", "old-oid", "perm-old"),       # not the account holding it now: ignored
    ])
    await accounts.ensure_loaded()

    assert accounts.holds("ana@x.com", "perm-new") and accounts.holds("ana@x.com", "new-oid")
    assert not accounts.holds("ana@x.com", "perm-old") and not accounts.holds("ana@x.com", "old-oid")
    assert not accounts.holds("ana@x.com", None)
    assert _saved(config)["other"] == {"ana@x.com": {"new-oid": "perm-new"}}

    restarted = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await restarted.ensure_loaded(["ana@x.com"])
    assert restarted.holds("ana@x.com", "perm-new")


@pytest.mark.asyncio
async def test_a_second_holders_id_is_noted_after_the_first_holders_was_saved() -> None:
    """The read value is the compare-and-set's expected value, so noting one more holder's id at an address that already
    has one must not change that value in place: a store that returns a fresh copy on each read would never match."""
    directory = _Directory()
    config = InMemoryConfigService()
    accounts = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await _admit(directory, accounts, [_user("dave@x.com", "gone")])
    await _admit(directory, accounts, [_user("dave@x.com", "acc-a"), _user("dave@x.com", "acc-b")])
    await accounts.note_other_ids([("dave@x.com", "acc-a", "perm-a")])

    await accounts.note_other_ids([("dave@x.com", "acc-b", "perm-b")])

    assert config.values[source_accounts_key(CONNECTOR, _bucket("dave@x.com"))]["other"] == {
        "dave@x.com": {"acc-a": "perm-a", "acc-b": "perm-b"}}


@pytest.mark.asyncio
async def test_with_several_holders_an_id_reaches_exactly_the_holder_it_names(world) -> None:
    """Two live accounts took an address over together: a grant naming one of them, by its listed id or its noted second
    id, reaches that account; a grant naming neither (or only the address) cannot be told apart and fails closed."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("dave@x.com", "gone")])
    await _admit(directory, accounts, [_user("dave@x.com", "acc-a"), _user("dave@x.com", "acc-b")])
    await accounts.note_other_ids([("dave@x.com", "acc-a", "perm-a"), ("dave@x.com", "acc-b", "perm-b")])
    await accounts.ensure_loaded()

    assert accounts.holder_ids("dave@x.com") == {"acc-a", "acc-b"}
    for granted in ("acc-a", "acc-b", "perm-a", "perm-b"):
        assert accounts.holds("dave@x.com", granted), granted
    for refused in ("gone", "perm-gone", None):
        assert not accounts.holds("dave@x.com", refused), refused


@pytest.mark.asyncio
async def test_a_second_id_two_holders_were_noted_with_is_ambiguous_and_fails_closed(world) -> None:
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("dave@x.com", "gone")])
    await _admit(directory, accounts, [_user("dave@x.com", "acc-a"), _user("dave@x.com", "acc-b")])
    await accounts.note_other_ids([("dave@x.com", "acc-a", "perm-x"), ("dave@x.com", "acc-b", "perm-x")])
    await accounts.ensure_loaded()

    assert not accounts.holds("dave@x.com", "perm-x")
    assert accounts.holds("dave@x.com", "acc-a") and accounts.holds("dave@x.com", "acc-b")


@pytest.mark.asyncio
async def test_a_second_id_stops_passing_once_its_account_no_longer_holds_the_address(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "a1")])
    await _admit(directory, accounts, [_user("ana@x.com", "a2")])
    await accounts.note_other_ids([("ana@x.com", "a2", "perm-a2")])

    await _admit(directory, accounts, [_user("ana@x.com", "a3")])
    await accounts.ensure_loaded()

    assert not accounts.holds("ana@x.com", "perm-a2") and accounts.holds("ana@x.com", "a3")
    assert _saved(config).get("other", {}) == {}


@pytest.mark.asyncio
async def test_a_second_id_noted_while_another_process_saves_the_same_bucket_keeps_both(world) -> None:
    """No shared lock across replicas: the note finds the bucket changed when it saves, reads it again and keeps the
    other replica's entry."""
    directory, accounts, config = world
    other = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))     # another replica
    ana = "a0@x.com"
    bo = next(f"a{i}@x.com" for i in range(1, 10_000) if _bucket(f"a{i}@x.com") == _bucket(ana))
    await _admit(directory, accounts, [_user(ana, "old-oid")])
    await _admit(directory, accounts, [_user(ana, "new-oid")])
    bucket_key = source_accounts_key(CONNECTOR, _bucket(ana))
    real_cas = config.compare_and_set_config
    saving, linked = asyncio.Event(), asyncio.Event()

    async def slow_cas(key: str, expected: object, new: object) -> bool:
        if key == bucket_key and not saving.is_set():
            saving.set()       # the note read the bucket and is about to save it
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(linked.wait(), 0.2)
        return await real_cas(key, expected, new)

    async def other_replica() -> None:
        await saving.wait()
        await other.before_link([_user(bo, "bo-oid")])
        linked.set()

    config.compare_and_set_config = slow_cas
    await asyncio.gather(accounts.note_other_ids([(ana, "new-oid", "perm-new")]), other_replica())

    assert _saved(config)["linked"][bo] == "bo-oid"
    assert _saved(config)["other"] == {ana: {"new-oid": "perm-new"}}


@pytest.mark.asyncio
async def test_another_process_reads_a_second_id_noted_after_it_loaded(world, monkeypatch) -> None:
    """Noting an id is a change: a process that loaded before it reads it once its copy is old, as for a new link."""
    from app.connectors.core.base.data_processor import source_accounts as module

    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "old-oid")])
    await _admit(directory, accounts, [_user("ana@x.com", "new-oid")])
    replica = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    now = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    await replica.ensure_loaded()
    assert not replica.holds("ana@x.com", "perm-new")

    await accounts.note_other_ids([("ana@x.com", "new-oid", "perm-new")])
    now[0] += module.STATE_MAX_AGE_SECONDS + 1
    await replica.ensure_loaded()

    assert replica.holds("ana@x.com", "perm-new")


@pytest.mark.asyncio
async def test_an_unlisted_accounts_address_handed_to_another_account_is_caught_from_its_grants(world) -> None:
    """A collaborator outside the directory is never listed; the grants that name it by address and id go through the
    same check."""
    directory, accounts, _ = world
    directory.nodes["guest@else.com"] = "node-guest"
    assert await accounts.before_grants([("Guest@else.com", "ext-1"), ("nobody@else.com", None), (None, "x")])
    directory.calls.clear()
    reads = directory.processor.get_app_user_links.await_count

    assert await accounts.before_grants([("guest@else.com", "ext-1")])          # known as it is: nothing read
    assert directory.processor.get_app_user_links.await_count == reads

    assert await accounts.before_grants([("guest@else.com", "ext-2")])          # the address went to another account
    assert directory.calls == [("remove", "guest@else.com")]
    await accounts.ensure_loaded()
    assert accounts.holds("guest@else.com", "ext-2") and not accounts.holds("guest@else.com", "ext-1")


@pytest.mark.asyncio
async def test_an_unlisted_accounts_handoff_is_judged_inside_an_incremental_run(world) -> None:
    """Every sync run sets a run id, and an incremental run never settles a change of hands. A grant naming the address
    with another account is the source saying who holds it now, so it is judged at once, not parked for a full sync."""
    directory, accounts, _ = world
    assert await accounts.before_grants([("guest@else.com", "ext-1")])
    directory.calls.clear()
    token = set_run_sync_id("incremental-1")
    try:
        assert await accounts.before_grants([("guest@else.com", "ext-2")])
        await accounts.ensure_loaded()
        assert directory.calls == [("remove", "guest@else.com")]
        assert accounts.holds("guest@else.com", "ext-2") and not accounts.holds("guest@else.com", "ext-1")
        directory.calls.clear()

        # An older grant later in the same run still names the earlier account: it neither takes the address back
        # nor joins the new account as a holder.
        assert await accounts.before_grants([("guest@else.com", "ext-1")])
        assert ("remove", "guest@else.com") not in directory.calls
        await accounts.ensure_loaded()
        assert accounts.holds("guest@else.com", "ext-2") and not accounts.holds("guest@else.com", "ext-1")
    finally:
        reset_run_sync_id(token)


@pytest.mark.asyncio
async def test_a_grant_page_naming_the_holder_earlier_in_the_run_does_not_make_a_new_account_a_holder(world) -> None:
    """Grants are no listing: a page that named the current holder earlier in the run does not keep the address with it
    when a later grant names a new account, and the earlier account's grants go."""
    directory, accounts, _ = world
    token = set_run_sync_id("incremental-1")
    try:
        assert await accounts.before_grants([("guest@else.com", "ext-1")])
        directory.calls.clear()
        assert await accounts.before_grants([("guest@else.com", "ext-1"), ("guest@else.com", "ext-2")])
        await accounts.ensure_loaded()
        assert directory.calls == [("remove", "guest@else.com")]
        assert accounts.holds("guest@else.com", "ext-2") and not accounts.holds("guest@else.com", "ext-1")
    finally:
        reset_run_sync_id(token)


@pytest.mark.asyncio
async def test_a_retired_account_named_by_grants_in_later_runs_stays_retired_until_a_listing_shows_it(world) -> None:
    directory, accounts, config = world
    assert await accounts.before_grants([("guest@else.com", "ext-1")])
    assert await accounts.before_grants([("guest@else.com", "ext-2")])
    directory.calls.clear()

    restarted = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    token = set_run_sync_id("incremental-2")
    try:
        assert await restarted.before_grants([("guest@else.com", "ext-1")])
    finally:
        reset_run_sync_id(token)
    await restarted.ensure_loaded()
    assert directory.calls == []
    assert restarted.holds("guest@else.com", "ext-2") and not restarted.holds("guest@else.com", "ext-1")

    # A listing that shows the earlier account with the address again gives it back.
    await _admit(directory, restarted, [_user("guest@else.com", "ext-1")])
    await restarted.ensure_loaded()
    assert restarted.holds("guest@else.com", "ext-1") and not restarted.holds("guest@else.com", "ext-2")
    assert _saved(config)["retired"] == {"guest@else.com": ["ext-2"]}


@pytest.mark.asyncio
async def test_an_unlisted_account_that_took_an_address_loses_nothing_on_later_pages_or_runs(world) -> None:
    """The stored link can keep naming the earlier account (a deleted agent stays linked); once the address went to the
    account a grant names, later pages and later runs must not remove that account's grants again."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "agent-5")])           # the staff listing linked her
    assert await accounts.before_grants([("ana@x.com", "end-31")])               # a ticket page names the end user
    assert directory.calls[-1] == ("remove", "ana@x.com")
    directory.calls.clear()

    assert await accounts.before_grants([("ana@x.com", "end-31"), ("bo@x.com", "end-32")])       # the next page
    restarted = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))  # the next run
    assert await restarted.before_grants([("ana@x.com", "end-31")])

    assert ("remove", "ana@x.com") not in directory.calls
    await restarted.ensure_loaded()
    assert restarted.holds("ana@x.com", "end-31") and not restarted.holds("ana@x.com", "agent-5")


@pytest.mark.asyncio
async def test_a_group_member_added_by_an_event_is_written_only_for_the_account_the_event_names() -> None:
    config = _Config()
    config.saved[source_accounts_key(CONNECTOR, _bucket("ana@x.com"))] = {"linked": {}, "reused": {"ana@x.com": "new"}}
    processor, _ = _processor(config)
    tx = MagicMock()
    tx.get_user_by_email = AsyncMock(return_value=SimpleNamespace(id="u-ana"))
    tx.get_user_group_by_external_id = AsyncMock(return_value=None)     # past the address check, the group is next

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[MagicMock]:
        yield tx

    processor.data_store_provider.transaction = transaction
    processor.skips_permission_writes = AsyncMock(return_value=False)

    assert not await processor.on_user_group_member_added("g1", "ana@x.com", PermissionType.READ, CONNECTOR, "old")
    assert not await processor.on_user_group_member_added("g1", "ana@x.com", PermissionType.READ, CONNECTOR)
    tx.get_user_group_by_external_id.assert_not_awaited()
    await processor.on_user_group_member_added("g1", "ana@x.com", PermissionType.READ, CONNECTOR, "new")
    tx.get_user_group_by_external_id.assert_awaited_once()


async def _settle_listing() -> None:
    async with grant_fence().shared():  # a grant write settles what the listing left open
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [True, False])
async def test_a_creator_stub_withdrawn_with_its_token_id_would_refuse_the_creators_own_account(world, full) -> None:
    # Why a connector withdraws a user who may hold a stand-in on its token's account under a stand-in id, never
    # the token id: the note below makes the creator's own account, listed later, look like the address changing hands.
    directory, accounts, _ = world
    await _pages(directory, accounts, "r1", [_user("owner@x.com", "token-account", Connectors.GITLAB)])
    node = directory.nodes["owner@x.com"]
    await accounts.note_withdrawn([SimpleNamespace(id=node, source_user_id="token-account", email="owner@x.com")])
    _withdraw(directory, "token-account")

    await _pages(directory, accounts, "r2", [_user("owner@x.com", "own-account", Connectors.GITLAB)], full=full)
    await _settle_listing()
    await accounts.ensure_loaded()

    assert ("remove", "owner@x.com") in directory.calls
    assert accounts.admits("owner@x.com", None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [True, False])
async def test_a_creator_stub_withdrawn_as_a_stand_in_admits_the_creators_own_account(world, full) -> None:
    directory, accounts, _ = world
    await _pages(directory, accounts, "r1", [_user("owner@x.com", "creator_auth", Connectors.GITLAB)])
    node = directory.nodes["owner@x.com"]
    await accounts.note_withdrawn([SimpleNamespace(id=node, source_user_id=f"creator_stale_{node}", email="owner@x.com")])
    _withdraw(directory, "creator_auth")

    await _pages(directory, accounts, "r2", [_user("owner@x.com", "own-account", Connectors.GITLAB)], full=full)
    await _settle_listing()
    await accounts.ensure_loaded()

    assert ("remove", "owner@x.com") not in directory.calls
    assert accounts.admits("owner@x.com", None)
    assert directory.links[node] == "own-account"


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [True, False])
async def test_a_withdrawn_account_listed_again_under_its_id_is_admitted(world, full) -> None:
    directory, accounts, _ = world
    await _pages(directory, accounts, "r1", [_user("bob@x.com", "3", Connectors.GITLAB)])
    node = directory.nodes["bob@x.com"]
    await accounts.note_withdrawn([SimpleNamespace(id=node, source_user_id="3", email="bob@x.com")])
    _withdraw(directory, "3")

    await _pages(directory, accounts, "rejoin", [_user("bob@x.com", "3", Connectors.GITLAB)], full=full)
    await _settle_listing()
    await accounts.ensure_loaded()

    assert ("remove", "bob@x.com") not in directory.calls
    assert accounts.admits("bob@x.com", None)
    assert directory.links[node] == "3"


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["present_first", "past_first"])
async def test_an_account_seen_with_the_address_earlier_never_takes_it_from_the_one_seen_later(world, order) -> None:
    """A source that names accounts as they were at a past time (a meeting report) passes that time with each pair.
    Read in either order, the account seen with the address later holds it: the earlier one's grants are refused,
    the later one's pass, and the earlier one is noted as retired, also for the next run."""
    directory, accounts, config = world
    past, present = ("guest@else.com", "ext-old", 1_000), ("guest@else.com", "ext-new", 2_000)
    first, second = (present, past) if order == "present_first" else (past, present)
    assert await accounts.before_grants([first])
    assert await accounts.before_grants([second])
    assert directory.calls == [("remove", "guest@else.com")]     # the address was read with two accounts: once
    await accounts.ensure_loaded()
    assert accounts.holds("guest@else.com", "ext-new") and not accounts.holds("guest@else.com", "ext-old")
    assert _saved(config)["retired"] == {"guest@else.com": ["ext-old"]}
    directory.calls.clear()

    restarted = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    for pair in (past, present, ("guest@else.com", "ext-new", 3_000)):
        assert await restarted.before_grants([pair])
    await restarted.ensure_loaded()
    assert directory.calls == []
    assert restarted.holds("guest@else.com", "ext-new") and not restarted.holds("guest@else.com", "ext-old")


@pytest.mark.asyncio
async def test_a_past_account_read_after_the_present_one_in_the_same_page_is_refused(world) -> None:
    directory, accounts, _ = world
    assert await accounts.before_grants([("guest@else.com", "ext-new", 2_000), ("guest@else.com", "ext-old", 1_000)])
    await accounts.ensure_loaded()
    assert accounts.holds("guest@else.com", "ext-new") and not accounts.holds("guest@else.com", "ext-old")


@pytest.mark.asyncio
async def test_a_time_does_not_reach_another_address_or_another_connector(world) -> None:
    """The time kept for one address is no reason to refuse an account at another address, nor at the same address on
    another connector, whose state is its own."""
    directory, accounts, config = world
    assert await accounts.before_grants([("guest@else.com", "ext-new", 2_000)])
    assert await accounts.before_grants([("other@else.com", "ext-old", 1_000)])
    other = SourceAccounts(directory.processor, "c2", config, logging.getLogger("t"))
    assert await other.before_grants([("guest@else.com", "ext-old", 1_000)])
    await accounts.ensure_loaded()
    await other.ensure_loaded()
    assert accounts.holds("other@else.com", "ext-old") and other.holds("guest@else.com", "ext-old")
    assert directory.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unknown_holder_time", "unknown_challenger_time", "same_time"])
async def test_times_that_cannot_order_two_accounts_grant_the_address_to_nobody(world, case) -> None:
    directory, accounts, config = world
    first, second = {
        "unknown_holder_time": (("guest@else.com", "ext-new", None), ("guest@else.com", "ext-old", 1_000)),
        "unknown_challenger_time": (("guest@else.com", "ext-new", 2_000), ("guest@else.com", "ext-old", None)),
        "same_time": (("guest@else.com", "ext-new", 2_000), ("guest@else.com", "ext-old", 2_000)),
    }[case]
    assert await accounts.before_grants([first])
    assert await accounts.before_grants([second])
    assert directory.calls == [("remove", "guest@else.com")]
    await accounts.ensure_loaded()
    for account in ("ext-new", "ext-old", None):
        assert not accounts.holds("guest@else.com", account)
    directory.calls.clear()

    # Later pages and runs, in any order, change nothing until a listing shows who holds the address. Where every time
    # is known, an account shown later than both would hold it (``test_who_holds_an_address_depends_on_the_times_only``).
    restarted = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    third = [] if case == "same_time" else [("guest@else.com", "ext-third", 3_000)]
    for pair in (second, first, *third):
        assert await restarted.before_grants([pair])
    await restarted.ensure_loaded()
    assert directory.calls == []
    assert not any(restarted.holds("guest@else.com", a) for a in ("ext-new", "ext-old", "ext-third"))
    await _admit(directory, restarted, [_user("guest@else.com", "ext-new")])
    await restarted.ensure_loaded()
    assert restarted.holds("guest@else.com", "ext-new") and not restarted.holds("guest@else.com", "ext-old")


@pytest.mark.asyncio
async def test_an_account_noted_before_times_were_kept_is_not_handed_over_by_a_dated_pair(world) -> None:
    """State an earlier version saved has no times: a dated pair naming another account cannot be ordered against the
    holder, so neither is granted the address, rather than the address moving to whichever was read last."""
    directory, accounts, config = world
    assert await accounts.before_grants([("guest@else.com", "ext-new")])     # an earlier version: no time
    restarted = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    assert await restarted.before_grants([("guest@else.com", "ext-old", 1_000)])
    await restarted.ensure_loaded()
    assert not restarted.holds("guest@else.com", "ext-new") and not restarted.holds("guest@else.com", "ext-old")


@pytest.mark.asyncio
@pytest.mark.parametrize("holder_from", ["listing", "earlier_version"])
@pytest.mark.parametrize("restart", [True, False])
@pytest.mark.parametrize("order", list(itertools.permutations(range(3))), ids=str)
async def test_a_holder_with_no_time_is_judged_alike_in_every_order(world, order, restart, holder_from) -> None:
    """It held the address from an unknown time until now, whether its own dated pair or another account's is read first:
    accounts shown before now overlap it, so nobody holds the address."""
    directory, accounts, config = world
    if holder_from == "listing":
        await _admit(directory, accounts, [_user("guest@else.com", "ext-a")])
    else:
        assert await accounts.before_grants([("guest@else.com", "ext-a")])
    pairs = [("ext-a", 3_000), ("ext-b", 1_000), ("ext-b", 5_000)]
    for i in order:
        if restart:
            accounts = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
        assert await accounts.before_grants([("guest@else.com", *pairs[i])])
    await accounts.ensure_loaded()
    assert not any(accounts.holds("guest@else.com", a) for a in ("ext-a", "ext-b", None))
    seen = _saved(config)["seen"]["guest@else.com"]
    assert seen["ext-a"][0] is None and seen["ext-b"] == [1_000, 5_000]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", list(itertools.permutations(range(3))), ids=str)
async def test_an_account_shown_after_a_holder_with_no_time_takes_the_address_in_every_order(world, order) -> None:
    """Of a holder whose start is unknown only its end tells: an account shown after that has the address, also where it
    was shown before too."""
    directory, accounts, _ = world
    assert await accounts.before_grants([("guest@else.com", "ext-a")])
    later = get_epoch_timestamp_in_ms() + 60_000
    pairs = [("ext-a", 3_000), ("ext-b", 1_000), ("ext-b", later)]
    for i in order:
        assert await accounts.before_grants([("guest@else.com", *pairs[i])])
    await accounts.ensure_loaded()
    assert {a for a in ("ext-a", "ext-b") if accounts.holds("guest@else.com", a)} == {"ext-b"}
    assert await accounts.before_grants([("guest@else.com", "ext-a", later + 1_000)])      # shown again: they overlap
    await accounts.ensure_loaded()
    assert not any(accounts.holds("guest@else.com", a) for a in ("ext-a", "ext-b", None))


@pytest.mark.asyncio
async def test_a_holder_with_no_time_keeps_the_address_while_only_it_is_shown(world) -> None:
    directory, accounts, config = world
    assert await accounts.before_grants([("guest@else.com", "ext-a")])
    directory.calls.clear()
    restarted = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    for at in (3_000, 1_000, None):
        assert await restarted.before_grants([("guest@else.com", "ext-a", at)])
    await restarted.ensure_loaded()
    assert restarted.admits("guest@else.com", "ext-a") and directory.calls in ([], [("link", ["ext-a"])])


@pytest.mark.asyncio
async def test_a_pair_that_says_nothing_new_reads_nothing_again(world) -> None:
    """A time inside the ones noted, and an unreadable one once that is noted, cost no read, page after page. A later one
    is saved without the stored links or a new marker version, which would make every loaded bucket be read again."""
    directory, accounts, config = world
    for at in (1_000, 3_000):
        assert await accounts.before_grants([("guest@else.com", "ext-a", at)])
    marker = dict(config.saved[source_accounts_key(CONNECTOR)])
    links = directory.processor.get_app_user_links.await_count
    assert await accounts.before_grants([("guest@else.com", "ext-a", 4_000)])
    assert config.saved[source_accounts_key(CONNECTOR)] == marker
    assert _saved(config)["seen"] == {"guest@else.com": {"ext-a": [1_000, 4_000]}}
    assert await accounts.before_grants([("guest@else.com", "ext-a", None)])
    reads = config.reads
    for at in (1_000, 2_000, 4_000, 9_000, None):
        assert await accounts.before_grants([("guest@else.com", "ext-a", at)])
    assert (config.reads, directory.processor.get_app_user_links.await_count) == (reads, links)


@pytest.mark.asyncio
async def test_a_later_time_saved_by_another_process_meanwhile_is_not_lost(world) -> None:
    directory, accounts, config = world
    other = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    for process in (accounts, other):
        assert await process.before_grants([("guest@else.com", "ext-a", 1_000)])
    assert await other.before_grants([("guest@else.com", "ext-a", 5_000)])
    assert await accounts.before_grants([("guest@else.com", "ext-a", 3_000)])
    assert await accounts.before_grants([("guest@else.com", "ext-b", 4_000)])
    await accounts.ensure_loaded()
    assert not any(accounts.holds("guest@else.com", a) for a in ("ext-a", "ext-b"))


@pytest.mark.asyncio
@pytest.mark.parametrize("order", list(itertools.permutations(range(3))), ids=str)
async def test_accounts_whose_times_overlap_hold_the_address_in_no_order(world, order) -> None:
    """One account is shown before and after another: whichever items are read first, neither is taken for the holder."""
    directory, accounts, _ = world
    shown = [("ext-a", 1_000), ("ext-b", 2_000), ("ext-a", 3_000)]
    for i in order:
        assert await accounts.before_grants([("guest@else.com", *shown[i])])
    await accounts.ensure_loaded()
    assert not any(accounts.holds("guest@else.com", a) for a in ("ext-a", "ext-b", None))


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(60))
async def test_who_holds_an_address_depends_on_the_times_only(seed) -> None:
    """Any accounts, times (some unreadable), pages and restarts: the account first shown after every other was last
    shown, and nobody when there is none. Read in three orders."""
    rng = random.Random(seed)
    shown = [(rng.choice(["a", "b", "c"]), rng.choice([None, *range(1, 9)] if seed % 4 == 0 else range(1, 30)))
             for _ in range(rng.randint(2, 6))]
    times: dict[str, list] = {}
    for account, at in shown:
        times.setdefault(account, []).append(at)
    expected = {a for a, own in times.items() if len(times) == 1 or (
        None not in own and all(None not in o and max(o) < min(own) for b, o in times.items() if b != a))}
    for _ in range(3):
        rng.shuffle(shown)
        directory, config = _Directory(), _Config()
        accounts = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
        rest = list(shown)
        while rest:
            page = [rest.pop() for _ in range(min(len(rest), rng.randint(1, 3)))]
            assert await accounts.before_grants([("guest@else.com", *pair) for pair in page])
            if rng.random() < 0.3:
                accounts = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
        await accounts.ensure_loaded()
        held = {a for a in "abc" if a in times and accounts.holds("guest@else.com", a)}
        assert held == expected, shown
        assert len(times) == 1 or not accounts.holds("guest@else.com", None)


@pytest.mark.asyncio
async def test_a_full_sync_is_asked_for_when_grants_already_read_have_to_be_written_again(world) -> None:
    """Reading an earlier account's item takes the holder's grants once, and an incremental sync would not write them
    again; the same for an account that gets an address nobody held, and for the earlier one when the address passes on:
    its person may have another address by now."""
    directory, accounts, _ = world
    owe = directory.processor.owe_full_sync
    assert await accounts.before_grants([("guest@else.com", "ext-new", 2_000)])
    owe.assert_not_awaited()
    assert await accounts.before_grants([("guest@else.com", "ext-old", 1_000)])
    _asked(owe, changes=1)
    assert await accounts.before_grants([("guest@else.com", "ext-older", 500)])
    _asked(owe, changes=1)

    assert await accounts.before_grants([("next@else.com", "ext-a", 1_000)])
    assert await accounts.before_grants([("next@else.com", "ext-b", 2_000)])
    _asked(owe, changes=2)
    assert await accounts.before_grants([("next@else.com", "ext-a", 3_000)])
    assert await accounts.before_grants([("next@else.com", "ext-c", 4_000)])
    _asked(owe, changes=3)
    assert await accounts.before_grants([("next@else.com", "ext-c", 4_000), ("next@else.com", "ext-b", 2_000)])
    _asked(owe, changes=3)
    await accounts.ensure_loaded()
    assert accounts.holds("next@else.com", "ext-c")


@pytest.mark.asyncio
async def test_a_full_sync_that_starts_while_the_change_is_saved_does_not_serve_it(
    world: tuple[_Directory, SourceAccounts, _Config],
) -> None:
    """Content is read again outside a run too. The start of a full sync clears the request, and what that sync reads before
    the save it judges by the earlier state: the change still owes one."""
    directory, accounts, config = world
    assert await accounts.before_grants([("guest@else.com", "ext-new", 2_000)])
    owed: list[bool] = [False]
    directory.processor.owe_full_sync.side_effect = lambda _connector_id: owed.__setitem__(0, True)
    save, starts = config.compare_and_set_config, []

    async def a_full_sync_starts_first(key: str, expected: object, new: object) -> bool:
        if key != source_accounts_key(CONNECTOR) and not starts:
            starts.append(owed[0])
            owed[0] = False
        return await save(key, expected, new)

    config.compare_and_set_config = a_full_sync_starts_first
    assert await accounts.before_grants([("guest@else.com", "ext-old", 1_000)])

    assert starts == [True], "asked for before the save"
    assert _saved(config)["retired"] == {"guest@else.com": ["ext-old"]}
    assert owed == [True]


@pytest.mark.asyncio
async def test_a_request_that_fails_after_the_save_is_made_by_the_next_listing(
    world: tuple[_Directory, SourceAccounts, _Config],
) -> None:
    """A full sync that started in between cleared the first request, and the change, saved by then, is no news again."""
    directory, accounts, config = world
    owe = directory.processor.owe_full_sync
    assert await accounts.before_grants([("guest@else.com", "ext-new", 2_000)])
    owe.side_effect = [None, RuntimeError("store down")]
    with pytest.raises(RuntimeError, match="store down"):
        await accounts.before_grants([("guest@else.com", "ext-old", 1_000)])
    assert _saved(config)["retired"] == {"guest@else.com": ["ext-old"]}
    owe.side_effect = None
    owe.reset_mock()

    # another process, and what other changes save in between leaves the request open
    accounts = SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))
    await accounts._update_marker(changed=True, deleted_checked=None, fresh=())
    await _admit(directory, accounts, [_user("ana@x.com", "listed")])
    owe.assert_awaited_with(CONNECTOR)
    owe.reset_mock()
    await _admit(directory, accounts, [_user("ben@x.com", "listed-too")])
    owe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["after_the_other_asked", "before_the_save", "across_the_save"])
async def test_a_request_another_run_made_does_not_answer_a_change_saved_after_it(
    world: tuple[_Directory, SourceAccounts, _Config], when: str,
) -> None:
    """Two processes. One saves a change whose second request fails; the other, a listing that owes one too, asks, a full
    sync serves that before the change is saved, and the listing settles its own."""
    directory, accounts, config = world
    other, marker = _Directory(), source_accounts_key(CONNECTOR)
    listing = SourceAccounts(other.processor, CONNECTOR, config, logging.getLogger("t"))
    assert await accounts.before_grants([("guest@else.com", "ext-new", 2_000)])
    save, reached, saved, tasks = config.compare_and_set_config, asyncio.Event(), asyncio.Event(), []

    async def change() -> None:
        directory.processor.owe_full_sync.side_effect = [None, RuntimeError("store down")]
        with pytest.raises(RuntimeError, match="store down"):
            await accounts.before_grants([("guest@else.com", "ext-old", 1_000)])

    async def the_listing_asks(_connector_id: str) -> None:
        if other.processor.owe_full_sync.await_count == 2:
            if when == "after_the_other_asked":
                await change()
            elif when == "across_the_save":
                reached.set()
                await saved.wait()

    async def saving(key: str, expected: object, new: object) -> bool:
        if key != marker and "ext-old" in str(new) and not tasks:
            tasks.append(asyncio.create_task(_admit(other, listing, [_user("ana@x.com", "listed")])))
            await (tasks[0] if when == "before_the_save" else reached.wait())
        return await save(key, expected, new)

    other.processor.owe_full_sync.side_effect = the_listing_asks
    if when == "after_the_other_asked":
        config.saved[marker] = {**config.saved[marker], "owesFullSync": ["earlier"]}
        await _admit(other, listing, [_user("ana@x.com", "listed")])
    else:
        config.compare_and_set_config = saving
        await change()
        saved.set()
        await tasks[0]
    assert other.processor.owe_full_sync.await_count == 2
    assert _saved(config)["retired"] == {"guest@else.com": ["ext-old"]}

    for asks in (True, False):
        later = _Directory()
        await _admit(later, SourceAccounts(later.processor, CONNECTOR, config, logging.getLogger("t")), [_user("ben@x.com", "too")])
        assert later.processor.owe_full_sync.await_count == (2 if asks else 0)


@pytest.mark.asyncio
async def test_nothing_is_saved_when_the_full_sync_could_not_be_asked_for(world) -> None:
    directory, accounts, config = world
    assert await accounts.before_grants([("guest@else.com", "ext-new", 2_000)])
    before = _saved(config)
    directory.processor.owe_full_sync.side_effect = RuntimeError("store down")
    with pytest.raises(RuntimeError, match="store down"):
        await accounts.before_grants([("guest@else.com", "ext-old", 1_000)])
    assert _saved(config) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("at", "admitted"), [(-1_000, False), (1_000, True)], ids=["before", "after"])
async def test_an_account_shown_after_a_listed_one_was_withdrawn_takes_its_address(world, at, admitted) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "listed")])
    [listed] = await directory.processor.get_app_user_links(CONNECTOR)
    await accounts.note_withdrawn([listed])
    _withdraw(directory, "listed")
    _, withdrawn_at = _saved(config)["seen"]["ana@x.com"]["listed"]

    assert await accounts.before_grants([("ana@x.com", "outside", withdrawn_at + at)])

    await accounts.ensure_loaded()
    assert accounts.holds("ana@x.com", "outside") is admitted
    assert not accounts.holds("ana@x.com", "listed") and not accounts.holds("ana@x.com", None)
    # What the withdrawn account was shown with before does not bring it back.
    assert await accounts.before_grants([("ana@x.com", "listed", withdrawn_at - 5_000)])
    await accounts.ensure_loaded()
    assert not accounts.holds("ana@x.com", "listed")
    assert accounts.holds("ana@x.com", "outside") is admitted


@pytest.mark.asyncio
@pytest.mark.parametrize(("at", "holding"), [(-60_000, set()), (60_000, set()), (120_000, {"ext-b"})])
async def test_an_account_shown_with_an_address_two_live_accounts_hold(world, at, holding) -> None:
    """The two hold it together, as one, until the later time either was shown: an account shown after both takes the
    address, and one shown before that leaves it to nobody."""
    directory, accounts, _ = world
    await _admit(directory, accounts, [_user("guest@else.com", "ext-a"), _user("guest@else.com", "ext-c")])
    now = get_epoch_timestamp_in_ms()
    assert await accounts.before_grants([("guest@else.com", "ext-a", 100), ("guest@else.com", "ext-c", now + 90_000)])
    at += now
    directory.calls.clear()
    assert await accounts.before_grants([("guest@else.com", "ext-b", at)])
    await accounts.ensure_loaded()
    assert {a for a in ("ext-a", "ext-b", "ext-c") if accounts.holds("guest@else.com", a)} == holding


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["holder_first", "other_first"])
async def test_a_dated_pair_of_one_of_two_live_holders_does_not_split_them(world, order) -> None:
    """Both listed accounts hold the address, each from an unknown time until now, also the one no pair names."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("guest@else.com", "ext-a"), _user("guest@else.com", "ext-c")])
    directory.calls.clear()
    pairs = [("guest@else.com", "ext-a", 3_000), ("guest@else.com", "ext-b", 1_000)]
    for pair in pairs if order == "holder_first" else reversed(pairs):
        assert await accounts.before_grants([pair])
        await accounts.ensure_loaded()
        held = {a for a in ("ext-a", "ext-b", "ext-c") if accounts.admits("guest@else.com", a)}
        seen = _saved(config)["seen"]["guest@else.com"]
        assert seen["ext-a"][0] is None and seen["ext-c"][0] is None
        if pair[1] == "ext-a" and order == "holder_first":
            assert {"ext-a", "ext-c"} <= held and not [c for c in directory.calls if c[0] == "remove"]
        else:
            assert held == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_shown", ["before_it_left", "after_it_left"])
async def test_the_account_shown_after_a_listed_one_left_takes_the_address(world, first_shown) -> None:
    """The listed account is missing from a whole listing. A later meeting settles the address, also where the other
    account was shown with it before: until then nobody holds it, and what was refused is asked for again."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "listed"), _user("bo@x.com", "bo")])
    await accounts.note_unlisted([("bo", "bo@x.com")])
    assert directory.calls == [("link", ["listed", "bo"])]      # it left: its grants stay until another account is shown
    _, left_at = _saved(config)["seen"]["ana@x.com"]["listed"]
    if first_shown == "before_it_left":
        assert await accounts.before_grants([("ana@x.com", "outside", left_at - 1_000)])
        await accounts.ensure_loaded()
        assert not any(accounts.holds("ana@x.com", a) for a in ("listed", "outside", None))

    assert await accounts.before_grants([("ana@x.com", "outside", left_at + 1_000)])

    await accounts.ensure_loaded()
    assert accounts.holds("ana@x.com", "outside") and not accounts.holds("ana@x.com", "listed")
    _asked(directory.processor.owe_full_sync, changes=1)
    assert accounts.admits("bo@x.com", "bo")


@pytest.mark.asyncio
async def test_when_an_account_left_is_noted_once_and_not_moved_by_later_runs(world) -> None:
    """Each run lists without it and reads its own old meetings again: its end stays where the first run put it."""
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "listed")])
    await accounts.note_unlisted([])
    [_, left_at] = _saved(config)["seen"]["ana@x.com"]["listed"]
    await asyncio.sleep(0.005)
    for process in (accounts, SourceAccounts(directory.processor, CONNECTOR, config, logging.getLogger("t"))):
        assert await process.before_grants([("ana@x.com", "listed", 1_000)])
        await process.note_unlisted([])
        assert _saved(config)["seen"]["ana@x.com"]["listed"] == [None, left_at]

    # Listed again, it is back; gone once more, that is a new end.
    await _admit(directory, accounts, [_user("ana@x.com", "listed")])
    assert "seen" not in _saved(config) and accounts.admits("ana@x.com", "listed")
    await accounts.note_unlisted([])
    assert _saved(config)["seen"]["ana@x.com"]["listed"][1] > left_at


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [("listed", ""), ("listed", "renamed@x.com"), ("other", "Ana@x.com")])
async def test_an_account_or_address_still_listed_is_not_noted_as_gone(world, listed) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "listed")])
    before = _saved(config)
    await accounts.note_unlisted([listed])
    assert _saved(config) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("holder_from", ["listing", "earlier_version"])
async def test_a_holder_with_no_time_held_the_address_until_now_at_the_latest(world, holder_from) -> None:
    """Another account shown before now does not take the address from it, one shown after now does."""
    directory, accounts, config = world
    if holder_from == "listing":
        await _admit(directory, accounts, [_user("guest@else.com", "ext-a")])
    else:
        assert await accounts.before_grants([("guest@else.com", "ext-a")])
    assert await accounts.before_grants([("guest@else.com", "ext-b", 1_000)])
    await accounts.ensure_loaded()
    assert not any(accounts.holds("guest@else.com", a) for a in ("ext-a", "ext-b", None))
    _, until = _saved(config)["seen"]["guest@else.com"]["ext-a"]
    assert await accounts.before_grants([("guest@else.com", "ext-b", until + 1_000)])
    await accounts.ensure_loaded()
    assert accounts.holds("guest@else.com", "ext-b") and not accounts.holds("guest@else.com", "ext-a")


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", ["owe_full_sync", "save"])
async def test_the_same_pair_is_judged_again_after_a_change_that_failed(world, fails) -> None:
    """The holder's grants went and then the request for a full sync, or the save, failed: the same pair read again
    asks and saves, in the same process."""
    directory, accounts, config = world
    owe = directory.processor.owe_full_sync
    assert await accounts.before_grants([("guest@else.com", "ext-new", 2_000)])
    past = ("guest@else.com", "ext-old", 1_000)
    save = config.compare_and_set_config
    if fails == "save":
        config.compare_and_set_config = AsyncMock(side_effect=RuntimeError("store down"))
    else:
        owe.side_effect = RuntimeError("store down")
    with pytest.raises(RuntimeError, match="store down"):
        await accounts.before_grants([past])
    config.compare_and_set_config, owe.side_effect = save, None
    owe.reset_mock()

    assert await accounts.before_grants([past])

    _asked(owe, changes=1)
    assert _saved(config)["retired"] == {"guest@else.com": ["ext-old"]}
    await accounts.ensure_loaded()
    assert accounts.holds("guest@else.com", "ext-new") and not accounts.holds("guest@else.com", "ext-old")


@pytest.mark.asyncio
async def test_a_later_time_whose_save_failed_is_saved_when_it_is_read_again(world) -> None:
    directory, accounts, config = world
    assert await accounts.before_grants([("guest@else.com", "ext-a", 1_000)])
    save = config.compare_and_set_config
    config.compare_and_set_config = AsyncMock(side_effect=RuntimeError("store down"))
    with pytest.raises(RuntimeError, match="store down"):
        await accounts.before_grants([("guest@else.com", "ext-a", 5_000)])
    config.compare_and_set_config = save
    assert await accounts.before_grants([("guest@else.com", "ext-a", 5_000)])
    assert _saved(config)["seen"] == {"guest@else.com": {"ext-a": [1_000, 5_000]}}


@pytest.mark.asyncio
async def test_an_account_that_left_is_noted_by_the_next_run_when_the_save_failed(world) -> None:
    directory, accounts, config = world
    await _admit(directory, accounts, [_user("ana@x.com", "listed")])
    save = config.compare_and_set_config
    # The marker is saved, the bucket is not.
    config.compare_and_set_config = AsyncMock(side_effect=[True, RuntimeError("store down")])
    with pytest.raises(RuntimeError, match="store down"):
        await accounts.note_unlisted([])
    config.compare_and_set_config = save
    await accounts.note_unlisted([])
    assert "listed" in _saved(config)["seen"]["ana@x.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", ["save", "conflict"])
async def test_a_second_meeting_does_not_trust_a_change_whose_save_is_still_running(world, fails) -> None:
    """Two meetings with the same earlier account are read at one moment. The first one's change is not saved: the second
    waits and judges what is stored, so a grant to the earlier account is refused after it too."""
    directory, accounts, config = world
    assert await accounts.before_grants([("guest@else.com", "ext-new", 2_000)])
    past = ("guest@else.com", "ext-old", 1_000)
    save, saving, go_on, failed = config.compare_and_set_config, asyncio.Event(), asyncio.Event(), []

    async def failing_once(key: str, expected: object, new: object) -> bool:
        if not failed and key != source_accounts_key(CONNECTOR):
            failed.append(key)
            saving.set()
            await go_on.wait()
            if fails == "save":
                raise RuntimeError("store down")
            return False
        return await save(key, expected, new)

    config.compare_and_set_config = failing_once
    first = asyncio.create_task(accounts.before_grants([past]))
    await saving.wait()

    second = asyncio.create_task(accounts.before_grants([past]))
    await asyncio.sleep(0.01)       # as far as it gets while the save runs
    go_on.set()
    result, checked = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(result, RuntimeError) if fails == "save" else result is True
    assert checked is True

    await accounts.ensure_loaded(["guest@else.com"])        # as the second meeting's grants are written
    assert not accounts.admits("guest@else.com", "ext-old")
    assert _saved(config)["retired"] == {"guest@else.com": ["ext-old"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("held_by", ["outside", "nobody"])
async def test_a_listed_account_that_is_back_gets_its_address_and_a_full_sync(world, held_by) -> None:
    """Its grants went while the address was another account's or nobody's: an incremental listing asks for the full sync
    that writes them again, and the full one, which writes them itself, asks for none."""
    directory, accounts, config = world
    owe = directory.processor.owe_full_sync
    ana, bo = _user("ana@x.com", "listed"), _user("bo@x.com", "bo")
    await _pages(directory, accounts, "r1", [ana, bo])
    await accounts.note_unlisted([("bo", "bo@x.com")])
    left_at = _saved(config)["seen"]["ana@x.com"]["listed"][1]
    assert await accounts.before_grants([("ana@x.com", "outside", left_at + (1_000 if held_by == "outside" else -1_000))])
    owe.reset_mock()

    await _pages(directory, accounts, "r2", [ana, bo], full=False)
    _asked(owe, changes=1)
    await accounts.settle()
    owe.reset_mock()

    await _pages(directory, accounts, "r3", [ana, bo])
    await accounts.settle()
    await accounts.ensure_loaded()
    assert accounts.holds("ana@x.com", "listed") and not accounts.holds("ana@x.com", "outside")
    await _pages(directory, accounts, "r4", [ana, bo], full=False)
    owe.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_address_handed_on_by_a_listing_that_shows_no_times_asks_for_no_full_sync(world) -> None:
    """A connector whose grants carry no times: a withdrawn account's address passing on, again and again."""
    directory, accounts, _ = world
    await _pages(directory, accounts, "r0", [_user("ana@x.com", "a0")])
    for n in (1, 2):
        await accounts.note_withdrawn([SimpleNamespace(id="node-ana@x.com", email="ana@x.com", source_user_id=f"a{n - 1}")])
        await _pages(directory, accounts, f"r{n}", [_user("ana@x.com", f"a{n}")], full=False)
        await accounts.ensure_loaded()
        assert accounts.admits("ana@x.com", f"a{n}")
    directory.processor.owe_full_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_account_a_listing_took_the_address_from_gets_it_back_once_that_one_left(world) -> None:
    """The outside account held the address, the listed one came back and left again: a meeting after that counts."""
    directory, accounts, config = world
    ana = _user("ana@x.com", "listed")
    await _pages(directory, accounts, "r1", [ana])
    await accounts.note_unlisted([])
    left_at = _saved(config)["seen"]["ana@x.com"]["listed"][1]
    assert await accounts.before_grants([("ana@x.com", "outside", left_at + 1)])
    await _pages(directory, accounts, "r2", [ana])
    await accounts.settle()
    assert "seen" not in _saved(config) and _saved(config)["retired"] == {"ana@x.com": ["outside"]}
    await accounts.note_unlisted([])
    left_again = _saved(config)["seen"]["ana@x.com"]["listed"][1]

    assert await accounts.before_grants([("ana@x.com", "outside", left_again + 1_000)])

    await accounts.ensure_loaded()
    assert accounts.holds("ana@x.com", "outside") and not accounts.holds("ana@x.com", "listed")
