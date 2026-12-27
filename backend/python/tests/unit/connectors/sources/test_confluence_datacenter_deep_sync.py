"""Deep-sync-loop tests for ConfluenceDataCenterConnector.

Covers: run_sync, _sync_users, _sync_user_groups, _sync_spaces,
_sync_content, _sync_permission_changes_from_audit_log,
_fetch_permission_audit_content_ids, _extract_content_id_from_audit_record,
_sync_content_permissions_by_ids, _fetch_space_permissions,
_fetch_page_permissions, _fetch_comments_recursive,
_fetch_group_members, _extract_cursor_from_next_link.
"""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.connectors.sources.atlassian.core.confluence_access import ChildrenUnreadable

pytestmark = pytest.mark.confluence_datacenter

from app.config.constants.arangodb import Connectors, ProgressStatus
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.sources.atlassian.confluence_datacenter.connector import (
    CONTENT_EXPAND_PARAMS,
    TIME_OFFSET_HOURS,
    ConfluenceDataCenterConnector,
    ContentListing,
)
from app.models.entities import (
    AppUser,
    AppUserGroup,
    CommentRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.models.permission import EntityType, Permission, PermissionType


# ===========================================================================
# Helpers
# ===========================================================================


def _make_mock_deps():
    logger = logging.getLogger("test.confluence.deep")
    dep = MagicMock()
    dep.org_id = "org-conf-1"
    dep.on_new_app_users = AsyncMock()
    dep.get_app_user_links = AsyncMock(return_value=[])
    dep.on_new_user_groups = AsyncMock()
    dep.on_new_records = AsyncMock()
    dep.on_new_record_groups = AsyncMock()
    dep.skips_permission_writes = AsyncMock(return_value=False)
    dep.on_record_deleted = AsyncMock()
    dep.get_all_active_users = AsyncMock(return_value=[])
    dep.get_record_by_external_id = AsyncMock(return_value=None)
    dep.migrate_group_to_user_by_external_id = AsyncMock()

    dsp = MagicMock()
    mock_tx = MagicMock()
    mock_tx.get_record_by_external_id = AsyncMock(return_value=None)
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=False)
    dsp.transaction = MagicMock(return_value=mock_tx)

    cs = MagicMock()
    cs.get_config = AsyncMock()
    return logger, dep, dsp, cs


def _make_connector():
    logger, dep, dsp, cs = _make_mock_deps()
    return ConfluenceDataCenterConnector(logger, dep, dsp, cs, "conn-conf-1", "team", "test-user")


def _resp(status=200, data=None):
    resp = MagicMock()
    resp.status = status
    resp.json = MagicMock(return_value=data or {})
    resp.text = MagicMock(return_value="")
    return resp


def _space_rg(key="DEV", sid="s-1"):
    return RecordGroup(
        id=str(uuid4()),
        org_id="org-conf-1",
        external_group_id=sid,
        connector_id="conn-conf-1",
        connector_name=Connectors.CONFLUENCE,
        name=f"Space {key}",
        short_name=key,
        group_type=RecordGroupType.CONFLUENCE_SPACES,
    )


# ===========================================================================
# run_sync
# ===========================================================================


class TestConfluenceRunSync:

    @pytest.mark.asyncio
    async def test_raises_if_client_not_initialized(self):
        connector = _make_connector()
        connector.external_client = None
        connector.data_source = None

        with patch(
            "app.connectors.sources.atlassian.confluence_datacenter.connector.load_connector_filters",
            new_callable=AsyncMock,
        ) as mock_filters:
            from app.connectors.core.registry.filters import FilterCollection
            mock_filters.return_value = (FilterCollection(), FilterCollection())
            with pytest.raises(Exception, match="not initialized"):
                await connector.run_sync()

    @pytest.mark.asyncio
    async def test_full_sync_flow(self):
        connector = _make_connector()
        connector.external_client = MagicMock()
        connector.data_source = MagicMock()

        with patch(
            "app.connectors.sources.atlassian.confluence_datacenter.connector.load_connector_filters",
            new_callable=AsyncMock,
        ) as mock_filters:
            from app.connectors.core.registry.filters import FilterCollection
            mock_filters.return_value = (FilterCollection(), FilterCollection())
            connector._sync_users = AsyncMock()
            connector._sync_user_groups = AsyncMock()
            rg = _space_rg()
            connector._sync_spaces = AsyncMock(return_value=[rg])
            connector._sync_content = AsyncMock(return_value=ContentListing(full=True, complete=True, seen=frozenset(), checkpoint_key="k"))
            connector._sync_permission_changes_from_audit_log = AsyncMock()
            connector._sweep_placeholder_records = AsyncMock()

            await connector.run_sync()

            connector._sync_users.assert_awaited_once()
            connector._sync_user_groups.assert_awaited_once()
            connector._sync_spaces.assert_awaited_once()
            # For each space: pages + blogposts
            assert connector._sync_content.await_count == 2
            connector._sync_permission_changes_from_audit_log.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_syncs_content_for_multiple_spaces(self):
        connector = _make_connector()
        connector.external_client = MagicMock()
        connector.data_source = MagicMock()

        with patch(
            "app.connectors.sources.atlassian.confluence_datacenter.connector.load_connector_filters",
            new_callable=AsyncMock,
        ) as mock_filters:
            from app.connectors.core.registry.filters import FilterCollection
            mock_filters.return_value = (FilterCollection(), FilterCollection())
            connector._sync_users = AsyncMock()
            connector._sync_user_groups = AsyncMock()
            connector._sync_spaces = AsyncMock(return_value=[_space_rg("S1"), _space_rg("S2")])
            connector._sync_content = AsyncMock(return_value=ContentListing(full=True, complete=True, seen=frozenset(), checkpoint_key="k"))
            connector._sync_permission_changes_from_audit_log = AsyncMock()
            connector._sweep_placeholder_records = AsyncMock()

            await connector.run_sync()
            # 2 spaces * 2 types (page + blogpost) = 4
            assert connector._sync_content.await_count == 4


# ===========================================================================
# _sync_users (pagination loop)
# ===========================================================================


class TestSyncUsers:

    @pytest.mark.asyncio
    async def test_single_page_users(self):
        connector = _make_connector()
        ds = MagicMock()
        connector._server_version = (10, 2, 0)
        connector.data_entities_processor.get_app_user_links = AsyncMock(return_value=[])
        ds.get_active_users_v1 = AsyncMock(return_value=_resp(200, {
            "results": [
                {"type": "known", "userKey": "u1", "displayName": "User1", "email": "u1@x.com"},
            ],
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        await connector._sync_users()
        connector.data_entities_processor.on_new_app_users.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_paginates_until_less_than_batch(self):
        connector = _make_connector()

        call_count = 0

        async def mock_user_list(**kw):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _resp(200, {
                    "results": [
                        {"type": "known", "userKey": f"u{i}", "displayName": f"U{i}", "email": f"u{i}@x.com"}
                        for i in range(200)
                    ],
                })
            return _resp(200, {
                "results": [{"type": "known", "userKey": "u200", "displayName": "U200", "email": "u200@x.com"}],
            })

        ds = MagicMock()
        connector._server_version = (10, 2, 0)
        connector.data_entities_processor.get_app_user_links = AsyncMock(return_value=[])
        ds.get_active_users_v1 = AsyncMock(side_effect=mock_user_list)
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        await connector._sync_users()
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_skips_users_without_email(self):
        connector = _make_connector()
        ds = MagicMock()
        connector._server_version = (10, 2, 0)
        connector.data_entities_processor.get_app_user_links = AsyncMock(return_value=[])
        ds.get_active_users_v1 = AsyncMock(return_value=_resp(200, {
            "results": [
                {"type": "known", "userKey": "u1", "displayName": "NoEmail", "email": ""},
                {"type": "known", "userKey": "u2", "displayName": "HasEmail", "email": "u2@x.com"},
            ],
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        await connector._sync_users()
        # Only one user should be passed
        args = connector.data_entities_processor.on_new_app_users.call_args[0][0]
        assert len(args) == 1

    @pytest.mark.asyncio
    async def test_api_failure_breaks_loop(self):
        connector = _make_connector()
        ds = MagicMock()
        connector._server_version = (10, 2, 0)
        connector.data_entities_processor.get_app_user_links = AsyncMock(return_value=[])
        ds.get_active_users_v1 = AsyncMock(return_value=_resp(500, {}))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        # Should not raise but break the loop
        await connector._sync_users()


def _linked(key: str, email: str, node: str = "") -> AppUser:
    return AppUser(id=node or f"node-{key}", app_name=Connectors.CONFLUENCE_DATA_CENTER, connector_id="conn-conf-1",
                   source_user_id=key, email=email, full_name=key)


def _listing(*pages: list[tuple[str, str]], cut: bool = False) -> MagicMock:
    """A user list of these (userKey, email) pages; ``cut``: the page after the last one fails."""
    responses = [_resp(200, {"results": [{"userKey": k, "displayName": k, "email": e} for k, e in rows],
                             "_links": {"next": "/more"} if i < len(pages) - 1 or cut else {}})
                 for i, rows in enumerate(pages)]
    ds = MagicMock()
    ds.get_user_list_v1 = AsyncMock(side_effect=responses + ([_resp(500, {})] if cut else []))
    return ds


class _Links:
    """The stored links as ``batch_upsert_app_users`` keeps them: one per user node, found by address, whose source
    id the last save of that address overwrites."""

    def __init__(self, *links: AppUser) -> None:
        self.links = list(links)

    def get(self) -> list[SimpleNamespace]:
        """As ``get_app_user_links`` answers: guests included."""
        return [SimpleNamespace(id=u.id, source_user_id=u.source_user_id, email=u.email) for u in self.links]

    def save(self, users: list[AppUser]) -> None:
        for user in users:
            mine = [u for u in self.links if u.email.lower() == user.email.lower()]
            if mine:
                for u in mine:
                    u.source_user_id = user.source_user_id
            else:
                self.links.append(_linked(user.source_user_id, user.email))

    def keys(self, email: str) -> list[str]:
        return sorted(u.source_user_id for u in self.links if u.email.lower() == email)

    def withdraw(self, node: str) -> None:
        self.links = [u for u in self.links if u.id != node]


class TestAnAddressGivenToANewAccount:
    """A user key never changes, so an address whose one link names another key than the one account listed with it
    went to a new account: that user's grants were the old account's, and go before the new key is linked."""

    @staticmethod
    def _connector(links: _Links, ds: MagicMock) -> tuple[ConfluenceDataCenterConnector, list[tuple]]:
        connector = _make_connector()
        connector._server_version = (9, 1, 0)  # before the active list: these listings are /user/list pages
        calls: list[tuple] = []
        dep = connector.data_entities_processor

        def link(users: list[AppUser]) -> None:
            calls.append(("link", [u.source_user_id for u in users]))
            links.save(users)

        dep.get_app_user_links = AsyncMock(side_effect=lambda *a, **kw: links.get())
        dep.get_all_app_users = AsyncMock(return_value=[])  # org members only: none of these links count there
        dep.remove_user_node_access_to_connector = AsyncMock(side_effect=lambda c, node: calls.append(("strip", node)) or 2)
        dep.remove_user_access_to_connector = AsyncMock(side_effect=AssertionError("by node only"))

        def withdraw(_c: str, node: str) -> int:
            calls.append(("withdraw", node))
            links.withdraw(node)
            return 2

        dep.withdraw_user_from_connector = AsyncMock(side_effect=withdraw)
        dep.on_new_app_users = AsyncMock(side_effect=link)
        dep.migrate_group_to_user_by_external_id = AsyncMock(
            side_effect=lambda **kw: calls.append(("migrate", kw["group_external_id"])))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        return connector, calls

    @staticmethod
    def _strips(calls: list[tuple]) -> list[tuple]:
        return [c for c in calls if c[0] == "strip"]

    @staticmethod
    def _withdrawals(calls: list[tuple]) -> list[tuple]:
        return [c for c in calls if c[0] == "withdraw"]

    @pytest.mark.asyncio
    async def test_strips_the_old_users_grants_by_node_before_the_new_key_is_linked(self) -> None:
        # Same domain, a longer address, the same local part elsewhere: other people, each on their own key.
        near = [("k-dd", "dd@x.com"), ("k-co", "d@x.co"), ("k-y", "d@y.com")]
        links = _Links(_linked("k-old", "D@x.com", "node-d"), *(_linked(k, e) for k, e in near))
        connector, calls = self._connector(links, _listing([*near, ("k-new", "d@x.com")]))

        await connector._sync_users()

        assert self._strips(calls) == [("strip", "node-d")]
        assert calls.index(("strip", "node-d")) < calls.index(("link", ["k-new"])) < calls.index(("migrate", "k-new"))
        assert ("link", ["k-dd", "k-co", "k-y"]) in calls
        assert links.keys("d@x.com") == ["k-new"], "the link stays, now naming the new key"

    @pytest.mark.asyncio
    async def test_a_guest_link_whose_address_goes_to_a_new_key_is_stripped_by_node_before_linking(self) -> None:
        """A user linked without org membership (written as a guest by another connector) is not among the org's
        members, but its link changes hands the same way."""
        links = _Links(_linked("k-old", "g@x.com", "node-guest"))
        connector, calls = self._connector(links, _listing([("k-new", "g@x.com")]))

        await connector._sync_users()

        assert self._strips(calls) == [("strip", "node-guest")]
        assert calls.index(("strip", "node-guest")) < calls.index(("link", ["k-new"])) < calls.index(("migrate", "k-new"))

    @pytest.mark.asyncio
    async def test_an_old_key_listed_with_another_address_does_not_hold_this_one(self) -> None:
        links = _Links(_linked("k-old", "a@x.com", "node-a"))
        connector, calls = self._connector(links, _listing([("k-new", "a@x.com"), ("k-old", "b@x.com")]))

        await connector._sync_users()

        assert self._strips(calls) == [("strip", "node-a")]

    @pytest.mark.asyncio
    async def test_a_key_linked_at_another_address_that_takes_this_one_strips_only_this_ones_user(self) -> None:
        """The key that now holds the address was linked at another address, which is not listed any more: the
        address it took loses the old key's grants, and the other address loses the key's link and grants."""
        links = _Links(_linked("k-d", "d@x.com", "node-d"), _linked("k-c", "c@x.com", "node-c"))
        connector, calls = self._connector(links, _listing([("k-c", "d@x.com")]))

        await connector._sync_users()

        assert self._strips(calls) == [("strip", "node-d")]
        assert self._withdrawals(calls) == [("withdraw", "node-c")]
        assert links.keys("d@x.com") == ["k-c"] and links.keys("c@x.com") == []

    @pytest.mark.asyncio
    async def test_a_failed_removal_links_nothing_and_the_next_pass_strips_and_links(self) -> None:
        links = _Links(_linked("k-old", "d@x.com", "node-d"))
        connector, calls = self._connector(links, _listing([("k-new", "d@x.com")]))
        connector.data_entities_processor.remove_user_node_access_to_connector = AsyncMock(
            side_effect=RuntimeError("store down"))

        with pytest.raises(RuntimeError):
            await connector._sync_users()
        assert links.keys("d@x.com") == ["k-old"] and not [c for c in calls if c[0] == "link"]

        connector, calls = self._connector(links, _listing([("k-new", "d@x.com")]))
        await connector._sync_users()
        assert self._strips(calls) == [("strip", "node-d")] and links.keys("d@x.com") == ["k-new"]

    @pytest.mark.asyncio
    async def test_later_passes_remove_nothing(self) -> None:
        links = _Links(_linked("k-old", "d@x.com", "node-d"))
        for n in range(3):
            connector, calls = self._connector(links, _listing([("k-new", "d@x.com")]))
            await connector._sync_users()
            assert len(self._strips(calls)) == (1 if n == 0 else 0)
            assert links.keys("d@x.com") == ["k-new"]

    @pytest.mark.asyncio
    async def test_a_listing_cut_short_acts_on_what_was_listed(self) -> None:
        links = _Links(_linked("k-old", "d@x.com", "node-d"))
        connector, calls = self._connector(links, _listing([("k-new", "d@x.com")], cut=True))

        await connector._sync_users()

        assert self._strips(calls) == [("strip", "node-d")]
        assert links.keys("d@x.com") == ["k-new"], "the old key resolves to nobody once the new one is linked"

    # Data Center allows one address on two accounts. (stored keys, listed pages): every shape of a shared address.
    SHARED = {
        "two_stored_one_listed": (["k-a", "k-b"], [[("k-c", "s@x.com")]]),
        "one_stored_two_listed_new_first": (["k-a"], [[("k-b", "s@x.com"), ("k-a", "s@x.com")]]),
        "one_stored_two_listed_old_first": (["k-a"], [[("k-a", "s@x.com"), ("k-b", "s@x.com")]]),
        "one_stored_two_listed_new_on_a_later_page": (["k-a"], [[("k-a", "s@x.com")], [("k-b", "s@x.com")]]),
        "one_stored_two_listed_old_on_a_later_page": (["k-a"], [[("k-b", "s@x.com")], [("k-a", "s@x.com")]]),
        "one_stored_two_new_listed": (["k-a"], [[("k-b", "s@x.com")], [("k-c", "s@x.com")]]),
        "two_stored_two_listed": (["k-a", "k-b"], [[("k-b", "s@x.com"), ("k-c", "s@x.com")]]),
    }

    @staticmethod
    async def _as_main(stored: list[str], pages: list, cut: bool) -> list[str]:
        """The links main's sync leaves: every listed user saved in listing order."""
        links = _Links(*(_linked(k, "s@x.com", f"node-{i}") for i, k in enumerate(stored)))
        links.save([_linked(k, e) for rows in pages for k, e in rows])
        return links.keys("s@x.com")

    @pytest.mark.parametrize("cut", [False, True], ids=["read_in_full", "cut_short"])
    @pytest.mark.parametrize("shape", list(SHARED))
    @pytest.mark.asyncio
    async def test_an_address_held_by_two_accounts_is_left_as_it_was(self, shape: str, cut: bool) -> None:
        stored, pages = self.SHARED[shape]
        links = _Links(*(_linked(k, "s@x.com", f"node-{i}") for i, k in enumerate(stored)))
        for _ in range(3):
            want = await self._as_main([u.source_user_id for u in links.links], pages, cut)
            connector, calls = self._connector(links, _listing(*pages, cut=cut))
            await connector._sync_users()
            assert not self._strips(calls)
            assert links.keys("s@x.com") == want

    # An account whose address changed: its key is listed with another address, and the old one with nobody.
    @pytest.mark.asyncio
    async def test_a_key_listed_at_a_new_address_takes_its_old_addresses_link_and_grants(self) -> None:
        links = _Links(_linked("k-c", "c@x.com", "node-c"), _linked("k-a", "a@x.com", "node-a"))
        connector, calls = self._connector(links, _listing([("k-a", "a@x.com"), ("k-c", "new-c@x.com")]))

        await connector._sync_users()

        assert self._withdrawals(calls) == [("withdraw", "node-c")]
        assert not self._strips(calls), "the new address had no link: nothing of it to strip"
        assert links.keys("c@x.com") == [] and links.keys("new-c@x.com") == ["k-c"]
        assert links.keys("a@x.com") == ["k-a"], "an unrelated user keeps their link"

    @pytest.mark.asyncio
    async def test_a_guest_at_the_old_address_is_withdrawn_the_same_way(self) -> None:
        """The user at c@x.com has no org membership (``get_all_app_users`` lists none of these links), so only the
        store's links show it; its key now shows another address."""
        links = _Links(_linked("k-c", "c@x.com", "node-guest"))
        connector, calls = self._connector(links, _listing([("k-c", "new-c@x.com")]))
        assert await connector.data_entities_processor.get_all_app_users() == []

        await connector._sync_users()

        assert self._withdrawals(calls) == [("withdraw", "node-guest")]
        assert links.keys("c@x.com") == []

    @pytest.mark.asyncio
    async def test_a_listing_cut_short_withdraws_nothing(self) -> None:
        links = _Links(_linked("k-c", "c@x.com", "node-c"))
        connector, calls = self._connector(links, _listing([("k-c", "new-c@x.com")], cut=True))

        await connector._sync_users()

        assert not self._withdrawals(calls)
        assert links.keys("c@x.com") == ["k-c"]

    @pytest.mark.asyncio
    async def test_a_failed_withdrawal_raises_and_the_next_pass_withdraws(self) -> None:
        links = _Links(_linked("k-c", "c@x.com", "node-c"))
        connector, calls = self._connector(links, _listing([("k-c", "new-c@x.com")]))
        connector.data_entities_processor.withdraw_user_from_connector = AsyncMock(side_effect=RuntimeError("down"))

        with pytest.raises(RuntimeError):
            await connector._sync_users()
        assert links.keys("c@x.com") == ["k-c"], "the link stays for the next pass to find"

        connector, calls = self._connector(links, _listing([("k-c", "new-c@x.com")]))
        await connector._sync_users()
        assert self._withdrawals(calls) == [("withdraw", "node-c")] and links.keys("c@x.com") == []

    @pytest.mark.asyncio
    async def test_later_passes_withdraw_nothing_after_an_address_change(self) -> None:
        links = _Links(_linked("k-c", "c@x.com", "node-c"))
        for n in range(3):
            connector, calls = self._connector(links, _listing([("k-c", "new-c@x.com")]))
            await connector._sync_users()
            assert len(self._withdrawals(calls)) == (1 if n == 0 else 0)
            assert links.keys("new-c@x.com") == ["k-c"]

    @pytest.mark.asyncio
    async def test_an_address_change_on_the_active_list_withdraws_the_old_address_and_the_unlisted_key(self) -> None:
        """From 9.3 the active list also withdraws keys it no longer shows; both withdrawals run on one listing."""
        links = _Links(_linked("k-c", "c@x.com", "node-c"), _linked("k-a", "a@x.com", "node-a"),
                       _linked("k-gone", "g@x.com", "node-g"))
        ds = MagicMock()
        ds.get_active_users_v1 = AsyncMock(return_value=_resp(200, {"results": [
            {"type": "known", "userKey": k, "displayName": k, "email": e}
            for k, e in [("k-a", "a@x.com"), ("k-c", "new-c@x.com")]]}))
        connector, calls = self._connector(links, ds)
        connector._server_version = (10, 2, 0)
        connector._authenticated_source_user_id = "k-a"  # no key is withdrawn until the connector's own account is read
        dep = connector.data_entities_processor
        dep.withdraw_app_user_access = AsyncMock()

        await connector._sync_users()

        assert self._withdrawals(calls) == [("withdraw", "node-c")]
        assert links.keys("c@x.com") == [] and links.keys("new-c@x.com") == ["k-c"]
        assert links.keys("a@x.com") == ["k-a"]
        dep.withdraw_app_user_access.assert_awaited_once()
        assert [u.source_user_id for u in dep.withdraw_app_user_access.call_args[0][1]] == ["k-gone"]

    # Shapes where the old address is still someone's, or the key is not on exactly one address: left as on main.
    KEPT = {
        "old_address_still_listed_with_the_key": ([("k-c", "c@x.com"), ("k-c", "new-c@x.com")]),
        "key_on_two_new_addresses": ([("k-c", "b@x.com"), ("k-c", "new-c@x.com")]),
        "old_address_listed_with_another_key": ([("k-n", "c@x.com"), ("k-c", "new-c@x.com")]),
        "key_not_listed": ([("k-z", "z@x.com")]),
    }

    @pytest.mark.parametrize("shape", list(KEPT))
    @pytest.mark.asyncio
    async def test_no_withdrawal_unless_the_key_moved_and_its_old_address_is_nobodys(self, shape: str) -> None:
        links = _Links(_linked("k-c", "c@x.com", "node-c"))
        connector, calls = self._connector(links, _listing(self.KEPT[shape]))

        await connector._sync_users()

        assert not self._withdrawals(calls)

    @pytest.mark.asyncio
    async def test_an_old_address_two_users_share_is_left_as_it_was(self) -> None:
        links = _Links(_linked("k-c", "c@x.com", "node-c"), _linked("k-t", "C@x.com", "node-t"))
        connector, calls = self._connector(links, _listing([("k-c", "new-c@x.com")]))

        await connector._sync_users()

        assert not self._withdrawals(calls)

    @pytest.mark.asyncio
    async def test_a_failed_read_of_the_links_fails_the_user_sync(self) -> None:
        connector, calls = self._connector(_Links(), _listing([("k-new", "d@x.com")]))
        connector.data_entities_processor.get_app_user_links = AsyncMock(side_effect=RuntimeError("store down"))

        with pytest.raises(RuntimeError):
            await connector._sync_users()
        assert not calls


# ===========================================================================
# _sync_user_groups (pagination loop)
# ===========================================================================


class TestSyncUserGroups:

    @pytest.mark.asyncio
    async def test_single_page_groups(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_groups = AsyncMock(return_value=_resp(200, {
            "results": [{"id": "g1", "name": "devs"}],
            "size": 1,
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_group_members = AsyncMock(return_value=["u@x.com"])
        connector._transform_to_user_group = MagicMock(return_value=MagicMock())
        connector._get_app_users_by_emails = AsyncMock(return_value=[])

        await connector._sync_user_groups()
        connector.data_entities_processor.on_new_user_groups.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_group_without_id(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_groups = AsyncMock(return_value=_resp(200, {
            "results": [{"name": "noid"}],
            "size": 1,
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        await connector._sync_user_groups()

    @pytest.mark.asyncio
    async def test_pagination_stops_on_smaller_batch(self):
        connector = _make_connector()

        call_count = 0

        async def mock_get_groups(**kw):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _resp(200, {
                    "results": [{"id": f"g{i}", "name": f"g{i}"} for i in range(50)],
                    "size": 50,
                })
            return _resp(200, {
                "results": [{"id": "g99", "name": "last"}],
                "size": 1,
            })

        ds = MagicMock()
        ds.get_groups = AsyncMock(side_effect=mock_get_groups)
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_group_members = AsyncMock(return_value=[])
        connector._transform_to_user_group = MagicMock(return_value=MagicMock())
        connector._get_app_users_by_emails = AsyncMock(return_value=[])

        await connector._sync_user_groups()
        assert call_count == 2


# ===========================================================================
# _sync_spaces (cursor-based pagination)
# ===========================================================================


class TestSyncSpaces:

    @pytest.mark.asyncio
    async def test_single_page_spaces(self):
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        ds = MagicMock()
        ds.get_spaces_v1 = AsyncMock(return_value=_resp(200, {
            "results": [{"id": "s1", "name": "Dev Space", "key": "DEV"}],
            "_links": {"base": "https://company.atlassian.net/wiki"},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_space_permissions = AsyncMock(return_value=[])
        connector._transform_to_space_record_group = MagicMock(return_value=_space_rg())

        spaces = await connector._sync_spaces()
        assert len(spaces) == 1
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cursor_pagination(self):
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()

        call_count = 0

        async def mock_spaces_v1(**kw):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _resp(200, {
                    "results": [
                        {"id": str(i), "name": f"Space{i}", "key": f"S{i}"} for i in range(25)
                    ],
                    "_links": {
                        "base": "https://co.atlassian.net/wiki",
                        "next": "/rest/api/space?start=25",
                    },
                })
            return _resp(200, {
                "results": [{"id": "s99", "name": "Space99", "key": "S99"}],
                "_links": {"base": "https://co.atlassian.net/wiki"},
            })

        ds = MagicMock()
        ds.get_spaces_v1 = AsyncMock(side_effect=mock_spaces_v1)
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_space_permissions = AsyncMock(return_value=[])
        rg_sequence = [_space_rg(f"S{i}", sid=str(i)) for i in range(25)] + [_space_rg("S99", sid="99")]
        connector._transform_to_space_record_group = MagicMock(side_effect=rg_sequence)

        spaces = await connector._sync_spaces()
        assert len(spaces) == 26
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_api_failure_breaks_loop(self):
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        ds = MagicMock()
        ds.get_spaces_v1 = AsyncMock(return_value=_resp(500, {}))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        spaces = await connector._sync_spaces()
        assert len(spaces) == 0

    @pytest.mark.asyncio
    async def test_excluded_space_keys_filtered(self):
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterOperator, SyncFilterKey
        # Use MagicMock for sync_filters since FilterCollection is a Pydantic model
        mock_filter = MagicMock()
        mock_filter.get_operator = MagicMock(return_value=FilterOperator.NOT_IN)
        mock_filter.get_value = MagicMock(return_value=["EXCLUDE_ME"])
        mock_sync_filters = MagicMock()
        mock_sync_filters.get = MagicMock(return_value=mock_filter)
        connector.sync_filters = mock_sync_filters

        ds = MagicMock()
        ds.get_spaces_v1 = AsyncMock(return_value=_resp(200, {
            "results": [
                {"id": "s1", "name": "Keep", "key": "KEEP"},
                {"id": "s2", "name": "Exclude", "key": "EXCLUDE_ME"},
            ],
            "_links": {"base": "https://co.atlassian.net/wiki"},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_space_permissions = AsyncMock(return_value=[])
        connector._transform_to_space_record_group = MagicMock(return_value=_space_rg("KEEP"))

        spaces = await connector._sync_spaces()
        assert len(spaces) == 1


# ===========================================================================
# _sync_content (pages/blogposts pagination loop)
# ===========================================================================


class TestSyncContent:

    @pytest.mark.asyncio
    async def test_pages_single_batch(self):
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page_data = {
            "id": "pg1",
            "title": "TestPage",
            "type": "page",
            "space": {"id": 123},
            "childTypes": {"comment": {"value": False}},
            "children": {"attachment": {"results": []}},
        }
        ds = MagicMock()
        ds.get_pages_v1 = AsyncMock(return_value=_resp(200, {
            "results": [page_data],
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_page_permissions = AsyncMock(return_value=[])

        mock_update = MagicMock()
        mock_update.record = MagicMock()
        mock_update.record.id = "rec-1"
        mock_update.record.inherit_permissions = True
        mock_update.record.indexing_status = None
        connector._process_webpage_with_update = AsyncMock(return_value=mock_update)

        await connector._sync_content("DEV", RecordType.CONFLUENCE_PAGE)

        connector.data_entities_processor.on_new_records.assert_awaited_once()
        connector.pages_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blogposts_content_type(self):
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        ds = MagicMock()
        ds.get_blogposts_v1 = AsyncMock(return_value=_resp(200, {
            "results": [],
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        await connector._sync_content("DEV", RecordType.CONFLUENCE_BLOGPOST)
        # Should have called blogposts API, not pages API
        ds.get_blogposts_v1.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_pagination_with_next_start(self):
        """The next page starts after the items read, whatever offset the next link names."""
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        call_count = 0

        async def mock_pages(**kw):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                assert kw.get("start") is None
                return _resp(200, {
                    "results": [{"id": "p1", "title": "P1", "space": {"id": 1}, "childTypes": {"comment": {"value": False}}, "children": {"attachment": {"results": []}}}],
                    "_links": {"next": "/wiki/rest/api/content/search?start=50"},
                })
            assert kw.get("start") == 1
            return _resp(200, {
                "results": [{"id": "p2", "title": "P2", "space": {"id": 1}, "childTypes": {"comment": {"value": False}}, "children": {"attachment": {"results": []}}}],
                "_links": {},
            })

        ds = MagicMock()
        ds.get_pages_v1 = AsyncMock(side_effect=mock_pages)
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_page_permissions = AsyncMock(return_value=[])

        mock_update = MagicMock()
        mock_update.record = MagicMock()
        mock_update.record.id = "rec-1"
        mock_update.record.inherit_permissions = True
        mock_update.record.indexing_status = None
        connector._process_webpage_with_update = AsyncMock(return_value=mock_update)

        await connector._sync_content("DEV", RecordType.CONFLUENCE_PAGE)
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_comments_fetched_when_present(self):
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page_data = {
            "id": "pg1",
            "title": "TestPage",
            "space": {"id": 123},
            "childTypes": {"comment": {"value": True}},
            "children": {"attachment": {"results": []}},
        }

        ds = MagicMock()
        ds.get_pages_v1 = AsyncMock(return_value=_resp(200, {
            "results": [page_data],
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_page_permissions = AsyncMock(return_value=[])
        connector._fetch_comments_recursive = AsyncMock(return_value=[])

        mock_update = MagicMock()
        mock_update.record = MagicMock()
        mock_update.record.id = "rec-1"
        mock_update.record.inherit_permissions = True
        mock_update.record.indexing_status = None
        connector._process_webpage_with_update = AsyncMock(return_value=mock_update)

        await connector._sync_content("DEV", RecordType.CONFLUENCE_PAGE)
        # Should be called for footer + inline
        assert connector._fetch_comments_recursive.await_count == 2

    @pytest.mark.asyncio
    async def test_comments_fetched_without_childTypes(self):
        """Comments should be fetched even when childTypes.comment is absent (DC search omits it)"""
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        # Page without childTypes (typical DC response)
        page_data = {
            "id": "pg1",
            "title": "TestPage",
            "space": {"id": 123},
            "children": {"attachment": {"results": []}},
        }

        ds = MagicMock()
        ds.get_pages_v1 = AsyncMock(return_value=_resp(200, {
            "results": [page_data],
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_page_permissions = AsyncMock(return_value=[])
        connector._fetch_comments_recursive = AsyncMock(return_value=[])

        mock_update = MagicMock()
        mock_update.record = MagicMock()
        mock_update.record.id = "rec-1"
        mock_update.record.inherit_permissions = True
        mock_update.record.indexing_status = None
        connector._process_webpage_with_update = AsyncMock(return_value=mock_update)

        await connector._sync_content("DEV", RecordType.CONFLUENCE_PAGE)
        # Should still be called for footer + inline
        assert connector._fetch_comments_recursive.await_count == 2

    @pytest.mark.asyncio
    async def test_attachments_processed(self):
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()
        connector.indexing_filters = FilterCollection()
        connector.pages_sync_point = MagicMock()
        connector.pages_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.pages_sync_point.update_sync_point = AsyncMock()

        page_data = {
            "id": "pg1",
            "title": "TestPage",
            "space": {"id": 123},
            "childTypes": {"comment": {"value": False}},
            "children": {
                "attachment": {
                    "results": [
                        {"id": "att1", "title": "file.pdf", "metadata": {}, "extensions": {}}
                    ]
                }
            },
        }

        ds = MagicMock()
        ds.get_pages_v1 = AsyncMock(return_value=_resp(200, {
            "results": [page_data],
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._fetch_page_permissions = AsyncMock(return_value=[])

        mock_update = MagicMock()
        mock_update.record = MagicMock()
        mock_update.record.id = "rec-1"
        mock_update.record.inherit_permissions = True
        mock_update.record.indexing_status = None
        connector._process_webpage_with_update = AsyncMock(return_value=mock_update)

        mock_att_rec = MagicMock()
        mock_att_rec.indexing_status = None
        connector._transform_to_attachment_file_record = MagicMock(return_value=mock_att_rec)

        await connector._sync_content("DEV", RecordType.CONFLUENCE_PAGE)
        connector.data_entities_processor.on_new_records.assert_awaited()


# ===========================================================================
# _sync_permission_changes_from_audit_log
# ===========================================================================


class TestSyncPermissionChangesFromAuditLog:

    @pytest.mark.asyncio
    async def test_first_run_initializes_checkpoint(self):
        connector = _make_connector()
        connector.audit_log_sync_point = MagicMock()
        connector.audit_log_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.audit_log_sync_point.update_sync_point = AsyncMock()

        await connector._sync_permission_changes_from_audit_log()

        connector.audit_log_sync_point.update_sync_point.assert_awaited_once()
        # _fetch_permission_audit_logs should NOT be called on first run
        assert not hasattr(connector, '_fetch_permission_audit_logs_called')

    @pytest.mark.asyncio
    async def test_subsequent_run_fetches_audit_events(self):
        connector = _make_connector()
        connector.audit_log_sync_point = MagicMock()
        connector.audit_log_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time_ms": 1700000000000})
        connector.audit_log_sync_point.update_sync_point = AsyncMock()
        connector._fetch_permission_audit_content_ids = AsyncMock(return_value=["131103"])
        connector._sync_content_permissions_by_ids = AsyncMock()

        await connector._sync_permission_changes_from_audit_log()

        connector._fetch_permission_audit_content_ids.assert_awaited_once()
        connector._sync_content_permissions_by_ids.assert_awaited_once_with(["131103"])

    @pytest.mark.asyncio
    async def test_no_changes_still_updates_checkpoint(self):
        connector = _make_connector()
        connector.audit_log_sync_point = MagicMock()
        connector.audit_log_sync_point.read_sync_point = AsyncMock(return_value={"last_sync_time_ms": 1700000000000})
        connector.audit_log_sync_point.update_sync_point = AsyncMock()
        connector._fetch_permission_audit_content_ids = AsyncMock(return_value=[])

        await connector._sync_permission_changes_from_audit_log()

        connector.audit_log_sync_point.update_sync_point.assert_awaited()


# ===========================================================================
# _fetch_permission_audit_content_ids (DC Auditing API)
# ===========================================================================


class TestFetchPermissionAuditContentIds:

    @pytest.mark.asyncio
    async def test_extracts_content_ids(self):
        """Extract content IDs from DC Auditing API entities."""
        connector = _make_connector()
        ds = MagicMock()
        ds.get_auditing_events_v1 = AsyncMock(return_value=_resp(200, {
            "entities": [
                {
                    "timestamp": "2026-06-09T14:04:28.902Z",
                    "type": {"category": "Pages and blogs", "action": "Content restriction added"},
                    "affectedObjects": [
                        {"name": "My Page", "type": "Page", "id": "131103"},
                        {"name": "Dev", "type": "Space", "id": "65547"}
                    ]
                }
            ],
            "pagingInfo": {
                "lastPage": True,
                "nextPageCursor": None,
                "size": 1
            }
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        content_ids = await connector._fetch_permission_audit_content_ids(1700000000000, 1700001000000)
        assert "131103" in content_ids

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pages", [
        pytest.param([{"entities": [], "pagingInfo": {"lastPage": False, "nextPageCursor": None}}],
                     id="an-empty-page-that-is-not-the-last"),
        pytest.param([{"entities": [{"affectedObjects": [{"type": "Page", "id": "101"}]}]}], id="no-paging-info"),
        pytest.param([{"pagingInfo": {"lastPage": True}}], id="no-entities"),
        pytest.param([{"entities": [{"affectedObjects": [{"type": "Page", "id": "101"}]}],
                       "pagingInfo": {"lastPage": False, "nextPageCursor": {"cursor": "C1"}}}] * 3,
                     id="a-cursor-that-repeats"),
    ])
    async def test_an_audit_page_it_cannot_place_keeps_the_window(self, pages) -> None:
        """Unread, not the end: the caller keeps the audit checkpoint and reads the window again."""
        connector = _make_connector()
        ds = MagicMock()
        ds.get_auditing_events_v1 = AsyncMock(side_effect=[_resp(200, p) for p in pages])
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        assert await connector._fetch_permission_audit_content_ids(1700000000000, 1700001000000) is None

    @pytest.mark.asyncio
    async def test_pagination_with_page_cursor(self):
        """Test pageCursor-based pagination through multiple pages."""
        connector = _make_connector()

        call_count = 0

        async def mock_audit(**kw):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _resp(200, {
                    "entities": [
                        {
                            "type": {"category": "Pages and blogs"},
                            "affectedObjects": [
                                {"type": "Page", "name": "Page 1", "id": "101"},
                                {"type": "Space", "name": "ENG", "id": "1"}
                            ]
                        }
                    ],
                    "pagingInfo": {
                        "lastPage": False,
                        "nextPageCursor": "cursor-abc123",
                        "size": 1
                    }
                })
            return _resp(200, {
                "entities": [
                    {
                        "type": {"category": "Pages and blogs"},
                        "affectedObjects": [
                            {"type": "Page", "name": "Page 2", "id": "102"},
                            {"type": "Space", "name": "ENG", "id": "1"}
                        ]
                    }
                ],
                "pagingInfo": {
                    "lastPage": True,
                    "nextPageCursor": None,
                    "size": 1
                }
            })

        ds = MagicMock()
        ds.get_auditing_events_v1 = AsyncMock(side_effect=mock_audit)
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        content_ids = await connector._fetch_permission_audit_content_ids(1700000000000, 1700001000000)
        assert call_count == 2
        assert "101" in content_ids
        assert "102" in content_ids

    @pytest.mark.asyncio
    async def test_deduplicates_ids(self):
        """Ensure duplicate content IDs are deduplicated."""
        connector = _make_connector()
        ds = MagicMock()
        ds.get_auditing_events_v1 = AsyncMock(return_value=_resp(200, {
            "entities": [
                {
                    "type": {"category": "Pages and blogs"},
                    "affectedObjects": [
                        {"type": "Page", "name": "Same Page", "id": "131103"},
                        {"type": "Space", "name": "ENG", "id": "1"}
                    ]
                },
                {
                    "type": {"category": "Pages and blogs"},
                    "affectedObjects": [
                        {"type": "Page", "name": "Same Page Again", "id": "131103"},
                        {"type": "Space", "name": "ENG", "id": "1"}
                    ]
                },
                {
                    "type": {"category": "Pages and blogs"},
                    "affectedObjects": [
                        {"type": "Page", "name": "Different Page", "id": "131104"},
                        {"type": "Space", "name": "ENG", "id": "1"}
                    ]
                }
            ],
            "pagingInfo": {"lastPage": True, "size": 3}
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        content_ids = await connector._fetch_permission_audit_content_ids(1700000000000, 1700001000000)
        assert len(content_ids) == 2
        assert "131103" in content_ids
        assert "131104" in content_ids


# ===========================================================================
# _extract_content_id_from_audit_record (DC Auditing API)
# ===========================================================================


class TestExtractContentIdFromAuditRecord:

    def test_returns_page_id(self):
        """Extract page ID from DC audit record."""
        connector = _make_connector()
        record = {
            "type": {"category": "Pages and blogs"},
            "affectedObjects": [
                {"type": "Space", "name": "Dev Space", "id": "65547"},
                {"type": "Page", "name": "My Page", "id": "131103"}
            ]
        }
        assert connector._extract_content_id_from_audit_record(record) == "131103"

    def test_returns_blog_id(self):
        """Extract blog ID from DC audit record."""
        connector = _make_connector()
        record = {
            "type": {"category": "Pages and blogs"},
            "affectedObjects": [
                {"type": "Space", "name": "Dev", "id": "1"},
                {"type": "BlogPost", "name": "My Blog", "id": "131104"}
            ]
        }
        assert connector._extract_content_id_from_audit_record(record) == "131104"

    def test_returns_none_if_not_pages_and_blogs_category(self):
        """Return None for non-'Pages and blogs' category."""
        connector = _make_connector()
        record = {
            "type": {"category": "Content"},
            "affectedObjects": [
                {"type": "Space", "name": "S1", "id": "1"},
                {"type": "Page", "name": "P1", "id": "101"}
            ]
        }
        assert connector._extract_content_id_from_audit_record(record) is None

    def test_returns_none_if_no_space(self):
        """Permission change without Space is global, not content-level."""
        connector = _make_connector()
        record = {
            "type": {"category": "Pages and blogs"},
            "affectedObjects": [
                {"type": "Page", "name": "P1", "id": "101"}
            ]
        }
        assert connector._extract_content_id_from_audit_record(record) is None

    def test_returns_none_if_no_content(self):
        """Permission change with Space but no Page/Blog is space-level."""
        connector = _make_connector()
        record = {
            "type": {"category": "Pages and blogs"},
            "affectedObjects": [
                {"type": "Space", "name": "S1", "id": "1"}
            ]
        }
        assert connector._extract_content_id_from_audit_record(record) is None

    def test_returns_none_if_no_id(self):
        """Return None if content object has no ID field."""
        connector = _make_connector()
        record = {
            "type": {"category": "Pages and blogs"},
            "affectedObjects": [
                {"type": "Space", "name": "S1", "id": "1"},
                {"type": "Page", "name": "P1"}  # No ID field
            ]
        }
        assert connector._extract_content_id_from_audit_record(record) is None


# ===========================================================================
# _fetch_space_permissions (pagination loop)
# ===========================================================================


class TestFetchSpacePermissions:

    @pytest.mark.asyncio
    async def test_single_page_permissions(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_space_permissions_v1 = AsyncMock(return_value=_resp(200, [
            {
                "subjects": {"group": {"results": [{"id": "g1"}]}},
                "operation": {"operation": "read", "targetType": "space"},
            },
        ]))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._get_server_version = AsyncMock(return_value=(9, 1, 0))
        connector._group_permissions = AsyncMock(return_value=[])  # the administrators' grant, tested elsewhere
        connector._create_permission_from_principal = AsyncMock(return_value=Permission(
            entity_type=EntityType.GROUP, external_id="g1", type=PermissionType.READ
        ))

        perms = await connector._fetch_space_permissions("s1", "Dev Space")
        assert len(perms) == 1

    @pytest.mark.asyncio
    async def test_cursor_pagination(self):
        connector = _make_connector()

        ds = MagicMock()
        ds.get_space_permissions_v1 = AsyncMock(return_value=_resp(200, [
            {
                "subjects": {"group": {"results": [{"id": "g1"}]}},
                "operation": {"operation": "read", "targetType": "space"},
            },
            {
                "subjects": {"group": {"results": [{"id": "g2"}]}},
                "operation": {"operation": "read", "targetType": "space"},
            },
        ]))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._get_server_version = AsyncMock(return_value=(9, 1, 0))
        connector._group_permissions = AsyncMock(return_value=[])  # the administrators' grant, tested elsewhere
        connector._create_permission_from_principal = AsyncMock(
            side_effect=[
                Permission(entity_type=EntityType.GROUP, external_id="g1", type=PermissionType.READ),
                Permission(entity_type=EntityType.GROUP, external_id="g2", type=PermissionType.READ),
            ]
        )

        perms = await connector._fetch_space_permissions("s1", "Dev Space")
        assert len(perms) == 2

    @pytest.mark.asyncio
    async def test_api_failure_returns_none(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_space_permissions_v1 = AsyncMock(return_value=_resp(500, {}))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._get_server_version = AsyncMock(return_value=(9, 1, 0))

        perms = await connector._fetch_space_permissions("s1", "Dev")
        assert perms is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        connector = _make_connector()
        connector._get_fresh_datasource = AsyncMock(side_effect=RuntimeError("boom"))

        perms = await connector._fetch_space_permissions("s1", "Dev")
        assert perms is None


# ===========================================================================
# _fetch_page_permissions
# ===========================================================================


class TestFetchPagePermissions:

    @pytest.mark.asyncio
    async def test_returns_permissions(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_content_restriction_by_operation_v1 = AsyncMock(
            return_value=_resp(
                200,
                {"operation": "read", "restrictions": {"user": {"results": [{"userKey": "u1"}]}, "group": {"results": []}}},
            )
        )
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._transform_page_restriction_to_permissions = AsyncMock(return_value=[
            Permission(entity_type=EntityType.GROUP, external_id="g1", type=PermissionType.READ)
        ])

        connector._group_permissions = AsyncMock(return_value=[])  # the administrators' grant, tested elsewhere
        perms = await connector._fetch_page_permissions("pg1")
        assert len(perms) == 1

    @pytest.mark.asyncio
    async def test_api_failure_returns_none_not_empty(self):
        """Decision 76: "could not determine" is not "no restrictions"."""
        connector = _make_connector()
        ds = MagicMock()
        ds.get_content_restriction_by_operation_v1 = AsyncMock(
            return_value=_resp(500, {})
        )
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        perms = await connector._fetch_page_permissions("pg1")
        assert perms is None


# ===========================================================================
# _fetch_comments_recursive (pagination + recursion)
# ===========================================================================


class TestFetchCommentsRecursive:

    @pytest.mark.asyncio
    async def test_single_page_footer_comments(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_content_comments_v1 = AsyncMock(return_value=_resp(200, {
            "results": [
                {
                    "id": "c1",
                    "title": "Comment 1",
                    "extensions": {"location": "footer"},
                    "body": {"storage": {"value": "Hi"}},
                },
            ],
            "_links": {"base": "https://co.atlassian.net/wiki"},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._transform_to_comment_record = MagicMock(return_value=MagicMock())
        connector._fetch_attachment_file_records = AsyncMock(return_value=[])  # no attachments on these comments
        connector._fetch_comment_children_recursive = AsyncMock(return_value=[])

        comments = await connector._fetch_comments_recursive(
            "12345", "TestPage", "footer", [], "s1", "page", "node-1"
        )
        assert len(comments) == 1

    @pytest.mark.asyncio
    async def test_inline_comments_use_correct_api(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_content_comments_v1 = AsyncMock(return_value=_resp(200, {
            "results": [],
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        await connector._fetch_comments_recursive(
            "12345", "TestPage", "inline", [], "s1", "page", "node-1"
        )
        ds.get_content_comments_v1.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blogpost_footer_comments(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_content_comments_v1 = AsyncMock(return_value=_resp(200, {
            "results": [],
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        await connector._fetch_comments_recursive(
            "67890", "TestBlog", "footer", [], "s1", "blogpost", "node-1"
        )
        ds.get_content_comments_v1.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blogpost_inline_comments(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_content_comments_v1 = AsyncMock(return_value=_resp(200, {
            "results": [],
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        await connector._fetch_comments_recursive(
            "67890", "TestBlog", "inline", [], "s1", "blogpost", "node-1"
        )
        ds.get_content_comments_v1.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recursive_children(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_content_comments_v1 = AsyncMock(return_value=_resp(200, {
            "results": [
                {"id": "c1", "extensions": {"location": "footer"}, "body": {"storage": {"value": "x"}}},
            ],
            "_links": {"base": "https://co.atlassian.net/wiki"},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector._transform_to_comment_record = MagicMock(return_value=MagicMock())
        connector._fetch_attachment_file_records = AsyncMock(return_value=[])  # no attachments on these comments

        child_comment = (MagicMock(), [])
        connector._fetch_comment_children_recursive = AsyncMock(return_value=[child_comment])

        comments = await connector._fetch_comments_recursive(
            "12345", "TestPage", "footer", [], "s1", "page", "node-1"
        )
        # Parent + child
        assert len(comments) == 2

    @pytest.mark.asyncio
    async def test_an_api_failure_is_unread_not_empty(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.get_content_comments_v1 = AsyncMock(return_value=_resp(500, {}))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        with pytest.raises(ChildrenUnreadable):
            await connector._fetch_comments_recursive(
                "12345", "TestPage", "footer", [], "s1", "page", "node-1"
            )

    @pytest.mark.asyncio
    async def test_extract_storage_attachment_filenames(self):
        """Test parsing ri:filename from Confluence storage HTML"""
        from app.connectors.sources.atlassian.confluence_datacenter.connector import ConfluenceDataCenterConnector
        
        # Sample HTML with embedded attachment (from comment 131172)
        html = '''<p>test comment with attachment</p>
        <ac:image><ri:attachment ri:filename="Screenshot 2025-10-09 104312.PNG" /></ac:image>'''
        
        filenames = ConfluenceDataCenterConnector._extract_storage_attachment_filenames(html)
        assert len(filenames) == 1
        assert filenames[0] == "Screenshot 2025-10-09 104312.PNG"

    @pytest.mark.asyncio
    async def test_extract_storage_attachment_filenames_dedup(self):
        """Test that duplicate filenames are deduplicated"""
        from app.connectors.sources.atlassian.confluence_datacenter.connector import ConfluenceDataCenterConnector
        
        html = '''<p>
        <ri:attachment ri:filename="file.png" />
        <ri:attachment ri:filename="file.png" />
        <ri:attachment ri:filename="other.pdf" />
        </p>'''
        
        filenames = ConfluenceDataCenterConnector._extract_storage_attachment_filenames(html)
        assert len(filenames) == 2
        assert "file.png" in filenames
        assert "other.pdf" in filenames

    @pytest.mark.asyncio
    async def test_resolve_attachment_by_filename(self):
        """Test resolving attachment ID from filename"""
        from app.connectors.sources.atlassian.confluence_datacenter.connector import ConfluenceDataCenterConnector
        
        attachments = [
            {"id": "att123", "title": "Screenshot 2025-10-09 104312.PNG"},
            {"id": "att456", "title": "document.pdf"},
        ]
        
        # Exact match (case-insensitive)
        result = ConfluenceDataCenterConnector._resolve_attachment_by_filename(
            "screenshot 2025-10-09 104312.png", attachments
        )
        assert result == "att123"
        
        # No match
        result = ConfluenceDataCenterConnector._resolve_attachment_by_filename(
            "nonexistent.txt", attachments
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_comment_attachment_file_records(self):
        """Test _fetch_attachment_file_records creates FileRecords with correct parent_record_type"""
        connector = _make_connector()
        ds = MagicMock()
        ds.get_content_attachments_v1 = AsyncMock(return_value=_resp(200, {
            "results": [
                {
                    "id": "att789",
                    "title": "comment-attachment.pdf",
                    "extensions": {"fileSize": 1024, "mediaType": "application/pdf"},
                    "version": {"number": 1, "createdAt": "2024-01-01T00:00:00Z"},
                }
            ],
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        
        mock_file_record = MagicMock()
        mock_file_record.external_record_id = "att789"
        mock_file_record.indexing_status = None
        connector._transform_to_attachment_file_record = MagicMock(return_value=mock_file_record)

        permissions = []
        
        records = await connector._fetch_attachment_file_records(
            comment_id="131172",
            comment_record_type=RecordType.COMMENT,
            comment_node_id="node-comment-1",
            parent_space_id="123",
            attachments_indexing_enabled=True,
            permissions=permissions
        )
        
        # Should return one FileRecord
        assert len(records) == 1
        assert records[0][0] == mock_file_record
        assert records[0][1] == permissions
        
        # Verify _transform_to_attachment_file_record was called with correct parent_record_type
        connector._transform_to_attachment_file_record.assert_called_once()
        call_kwargs = connector._transform_to_attachment_file_record.call_args[1]
        assert call_kwargs["parent_record_type"] == RecordType.COMMENT
        assert call_kwargs["parent_external_record_id"] == "131172"
        assert call_kwargs["parent_node_id"] == "node-comment-1"

    @pytest.mark.asyncio
    async def test_embedded_page_attachment_not_duplicated(self):
        """Test that embedded page attachments already in DB are not duplicated"""
        connector = _make_connector()
        
        # Mock existing attachment in DB (page attachment 131171)
        existing_attachment = MagicMock()
        existing_attachment.external_record_id = "att131171"
        
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing_attachment
        )
        
        # Mock comment with embedded attachment
        comment_data = {
            "id": "131172",
            "extensions": {"location": "footer"},
            "body": {
                "storage": {
                    "value": '<ri:attachment ri:filename="Screenshot 2025-10-09 104312.PNG" />'
                }
            },
            "version": {"authorId": "admin", "createdAt": "2024-01-01T00:00:00Z", "number": 1},
        }
        
        # Mock page attachment that matches the filename
        page_attachments = [
            {"id": "att131171", "title": "Screenshot 2025-10-09 104312.PNG"}
        ]
        
        ds = MagicMock()
        ds.get_content_comments_v1 = AsyncMock(return_value=_resp(200, {
            "results": [comment_data],
            "_links": {"base": "https://dc.atlassian.net/wiki"},
        }))
        ds.get_content_attachments_v1 = AsyncMock(return_value=_resp(200, {
            "results": [],  # No comment attachments
            "_links": {},
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        
        mock_comment_record = MagicMock()
        mock_comment_record.id = "node-comment-1"
        connector._transform_to_comment_record = MagicMock(return_value=mock_comment_record)
        connector._fetch_comment_children_recursive = AsyncMock(return_value=[])

        comments = await connector._fetch_comments_recursive(
            "131165", "TestPage", "footer", [], "123", "page", "node-page-1",
            page_attachments=page_attachments, attachments_indexing_enabled=True
        )
        
        # Should only have the comment record, not a duplicate FileRecord for the attachment
        # (since attachment already exists in DB as page attachment)
        assert len(comments) == 1
        assert comments[0][0] == mock_comment_record


# ===========================================================================
# _sync_content_permissions_by_titles
# ===========================================================================


class TestSyncContentPermissionsByTitles:

    @pytest.mark.asyncio
    async def test_empty_titles_noop(self):
        connector = _make_connector()
        await connector._sync_content_permissions_by_titles([])
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_updates_existing_records_only(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.search_content_by_titles = AsyncMock(return_value=_resp(200, {
            "results": [
                {"id": "pg1", "title": "Page1", "type": "page"},
                {"id": "pg2", "title": "Page2", "type": "page"},
            ]
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)

        # Only pg1 exists in DB
        existing_record = MagicMock()
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda **kw: existing_record if kw.get("external_record_id") == "pg1" else None
        )
        connector._transform_to_webpage_record = MagicMock(return_value=MagicMock(inherit_permissions=True))
        connector._fetch_page_permissions = AsyncMock(return_value=[])

        await connector._sync_content_permissions_by_titles(["Page1", "Page2"])

        # Should update only pg1
        connector.data_entities_processor.on_new_records.assert_awaited_once()
        args = connector.data_entities_processor.on_new_records.call_args[0][0]
        assert len(args) == 1

    @pytest.mark.asyncio
    async def test_raises_on_failures(self):
        connector = _make_connector()
        ds = MagicMock()
        ds.search_content_by_titles = AsyncMock(return_value=_resp(200, {
            "results": [{"id": "pg1", "title": "Fail", "type": "page"}]
        }))
        connector._get_fresh_datasource = AsyncMock(return_value=ds)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=MagicMock())
        connector._transform_to_webpage_record = MagicMock(side_effect=RuntimeError("transform error"))

        with pytest.raises(ValueError, match="Failed to sync"):
            await connector._sync_content_permissions_by_titles(["Fail"])



class TestRevisionWithoutALicence:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("gated", "saved"), [(False, "7"), (True, "3")])
    async def test_a_record_whose_access_was_not_read_keeps_its_stored_revision(self, gated: bool, saved: str) -> None:
        """Without a licence key its access is not read: saved with the source's version, the next licensed read
        (a placeholder sweep's included) would take it as unchanged and never read that access."""
        connector = _make_connector()
        connector.data_entities_processor.skips_permission_writes = AsyncMock(return_value=gated)

        def page(revision: str) -> WebpageRecord:
            return WebpageRecord(
                record_name="page-B", record_type=RecordType.CONFLUENCE_PAGE, external_record_id="B", version=1,
                origin="CONNECTOR", connector_name=Connectors.CONFLUENCE, connector_id="conn-conf-1",
                is_placeholder=True, external_revision_id=revision,
            )

        connector._check_and_fetch_updated_page = AsyncMock(return_value=(page("7"), []))
        record, _ = await connector._check_and_fetch_updated_record("org-conf-1", page("3"))
        assert record.external_revision_id == saved
