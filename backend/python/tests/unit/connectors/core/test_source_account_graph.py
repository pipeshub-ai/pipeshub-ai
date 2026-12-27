"""The source-account setting and the account ids, without a store."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.source_accounts import (
    SourceAccountGraph,
    SourceAccountModeUnread,
    account_node_id,
    graph_mode_key,
)
from tests.support.in_memory_config import InMemoryConfigService


def _processor(config) -> DataSourceEntitiesProcessor:
    processor = DataSourceEntitiesProcessor(MagicMock(), MagicMock(), config)
    processor.org_id = "org1"
    return processor


async def test_the_setting_is_off_unless_it_says_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERM_SOURCE_ACCOUNTS", raising=False)      # with it, an absent setting reads as on
    config = InMemoryConfigService()
    processor = _processor(config)
    assert await processor._account_graph("c1") is None
    await config.set_config(graph_mode_key("c2"), {"enabled": "yes"})
    assert await processor._account_graph("c2") is None
    await config.set_config(graph_mode_key("c3"), {"enabled": True})
    graph = await processor._account_graph("c3")
    assert isinstance(graph, SourceAccountGraph) and graph.connector_id == "c3" and graph.org_id == "org1"


async def test_an_unreadable_setting_reads_as_off_and_is_read_again() -> None:
    config = InMemoryConfigService()
    await config.set_config(graph_mode_key("c1"), {"enabled": True})
    real = config.get_config
    config.get_config = AsyncMock(side_effect=RuntimeError("kv down"))
    processor = _processor(config)
    assert await processor._account_graph("c1") is None
    config.get_config = real
    assert await processor._account_graph("c1") is not None


def test_an_account_node_is_named_by_org_connector_and_source_id() -> None:
    assert account_node_id("o", "c", "s") == account_node_id("o", "c", "s")
    assert len({account_node_id("o", "c", "s"), account_node_id("o2", "c", "s"), account_node_id("o", "c2", "s"), account_node_id("o", "c", "s2")}) == 4


async def test_a_creator_stand_in_or_an_unknown_account_holds_no_grant() -> None:
    graph = SourceAccountGraph("c1", "org1", MagicMock())
    store = MagicMock(get_nodes_by_field_in=AsyncMock(return_value=[]))
    assert graph.node_id("creator_u1") is None
    assert await graph.principal(store, "creator_u1") is None
    assert await graph.principal(store, "s-unknown") is None
    store.get_nodes_by_field_in = AsyncMock(return_value=[{"_key": account_node_id("org1", "c1", "s1")}])
    assert await graph.principal(store, "s1") == (account_node_id("org1", "c1", "s1"), "sourceAccounts")



async def test_a_relink_for_a_known_user_links_that_user_not_another_holder_of_the_address() -> None:
    """A new account at a removed one's address: until the removal arrives, both hold it and a lookup can answer the old one."""
    graph = SourceAccountGraph("c1", "org1", MagicMock())
    tx = MagicMock(get_nodes_by_field_in=AsyncMock(return_value=[]), set_directory_link=AsyncMock(),
                   get_users_by_emails=AsyncMock(return_value={"a@x.io": MagicMock(id="old")}))
    await graph.relink(tx, ["a@x.io"], user_key="new")
    tx.set_directory_link.assert_awaited_once_with("new", "c1", "a@x.io", "org1")
    await graph.relink(tx, ["a@x.io", "nobody@x.io"])      # a sync knows addresses only
    assert [c.args[0] for c in tx.set_directory_link.await_args_list] == ["new", "old"]


async def test_an_account_write_that_fails_leaves_no_account_known() -> None:
    """The transaction rolls the accounts back, so a later grant must read the store again rather than trust them."""
    from app.config.constants.arangodb import Connectors
    from app.models.entities import AppUser

    graph = SourceAccountGraph("c1", "org1", MagicMock())
    tx = MagicMock(get_nodes_by_field_in=AsyncMock(return_value=[]), batch_upsert_nodes=AsyncMock(),
                   get_users_by_emails=AsyncMock(side_effect=RuntimeError("graph down")))
    user = AppUser(app_name=Connectors.CONFLUENCE, connector_id="c1", source_user_id="s-1", email="a@x.io", full_name="A")
    with pytest.raises(RuntimeError):
        await graph.upsert(tx, [user])
    assert graph._known == set()


def _hand_over_store(*docs: dict) -> MagicMock:
    return MagicMock(get_nodes_by_field_in=AsyncMock(return_value=list(docs)), set_source_account_state_if=AsyncMock(), set_directory_link=AsyncMock(),
                     get_users_by_emails=AsyncMock(return_value={"a@x.io": SimpleNamespace(id="u-1")}))


def _stored(sid: str, state: str, email: str = "a@x.io") -> dict:
    return {"_key": account_node_id("org1", "c1", sid), "sourceUserId": sid, "email": email, "state": state}


async def test_an_address_that_moves_ends_the_link_of_the_account_that_lost_it_and_brings_back_the_one_that_has_it() -> None:
    graph = SourceAccountGraph("c1", "org1", MagicMock())
    foreign = {**_stored("old", "listed"), "_key": account_node_id("org1", "c2", "old")}        # another connector's, same address
    tx = _hand_over_store(_stored("old", "listed"), _stored("left-long-ago", "listed"), _stored("back", "withdrawn"), foreign)
    await graph.hand_over(tx, "a@x.io", {"back"}, revive=True)
    assert tx.get_nodes_by_field_in.await_args_list[0].args == ("sourceAccounts", "email", ["a@x.io"])
    # each only while the account still has the address, and the one that is back only while it is withdrawn
    assert {c.args[0]: c.args[1:] for c in tx.set_source_account_state_if.await_args_list} == {
        account_node_id("org1", "c1", "old"): ("withdrawn", {"email": "a@x.io"}),
        account_node_id("org1", "c1", "left-long-ago"): ("withdrawn", {"email": "a@x.io"}),
        account_node_id("org1", "c1", "back"): ("unlisted", {"email": "a@x.io", "state": "withdrawn"}),
    }
    tx.set_directory_link.assert_awaited_once_with("u-1", "c1", "a@x.io", "org1")

    tx = _hand_over_store(_stored("old", "withdrawn"), _stored("back", "listed"))
    await graph.hand_over(tx, "a@x.io", {"back"}, revive=True)
    tx.set_source_account_state_if.assert_not_awaited()      # told again: the states are there, and a link a failed try left goes
    tx.set_directory_link.assert_awaited_once_with("u-1", "c1", "a@x.io", "org1")


async def test_a_listing_leaves_a_withdrawn_account_withdrawn() -> None:
    """The listing may be one an earlier run left open, and the account gone since."""
    graph = SourceAccountGraph("c1", "org1", MagicMock())
    tx = _hand_over_store(_stored("old", "listed"), _stored("gone-since", "withdrawn"))
    await graph.hand_over(tx, "a@x.io", {"gone-since"}, revive=False)
    assert [c.args[:2] for c in tx.set_source_account_state_if.await_args_list] == [(account_node_id("org1", "c1", "old"), "withdrawn")]


async def test_the_search_caches_go_after_the_link_ended() -> None:
    """Dropped before the write committed, a search in between would keep the old answer."""
    config = InMemoryConfigService()
    await config.set_config(graph_mode_key("c1"), {"enabled": True})
    processor = _processor(config)
    done: list[str] = []
    tx = _hand_over_store(_stored("old", "listed"))
    context = processor.data_store_provider.transaction.return_value
    context.__aenter__ = AsyncMock(return_value=tx)
    context.__aexit__ = AsyncMock(side_effect=lambda *_: done.append("committed"))
    changed = AsyncMock(side_effect=lambda *args: done.append(f"dropped {args}"))
    with patch("app.connectors.core.base.data_processor.data_source_entities_processor.notify_connector_permissions_changed", changed):
        await processor.source_accounts("c1").on_hand_over("a@x.io", set(), revive=True)
    tx.set_directory_link.assert_awaited_once()
    assert done == ["committed", "dropped ('c1', 'org1')"]


async def test_an_address_stays_as_it_was_while_the_setting_cannot_be_read() -> None:
    """Taken as off, the link would stay and the change be noted as made."""
    config = InMemoryConfigService()
    config.get_config = AsyncMock(side_effect=RuntimeError("kv down"))
    processor = _processor(config)
    with pytest.raises(RuntimeError, match="could not be read"):
        await processor.source_accounts("c1").on_hand_over("a@x.io", set(), revive=True)
    config.get_config = AsyncMock(return_value=None)
    await processor.source_accounts("c1").on_hand_over("a@x.io", set(), revive=True)      # off: no store call
    processor.data_store_provider.transaction.assert_not_called()


@pytest.mark.parametrize(("remove", "own_first"), [
    (lambda p: p.drop_withdrawn_grants("r1", "c1", lambda _: True), False),
    (lambda p: p.delete_principal_permission_from_record("r1", "a@x.io", "c1"), True),
    (lambda p: p.remove_user_grants_from_records(["r1"], {"a@x.io"}, "c1"), True),
], ids=["withdrawn", "one record", "many records"])
async def test_a_removal_takes_the_users_own_grant_and_fails_while_the_setting_cannot_be_read(remove, own_first) -> None:
    """Taken as off, the account would keep its grant and the caller would note the removal as made."""
    config = InMemoryConfigService()
    config.get_config = AsyncMock(side_effect=RuntimeError("kv down"))
    processor = _processor(config)
    processor.skips_permission_writes = AsyncMock(return_value=False)
    processor._grant_holders = AsyncMock(return_value=[("users", "u1")])

    async def delete(edges, **_kwargs) -> int:
        config.get_config = AsyncMock(return_value=None)
        await processor._account_graph("c1")      # another write reads the setting meanwhile: this one still missed it
        return len(edges)

    tx = MagicMock(get_user_by_email=AsyncMock(return_value=MagicMock(id="u1")), get_person_by_email=AsyncMock(return_value=None),
                   batch_delete_edges=AsyncMock(side_effect=delete))
    context = processor.data_store_provider.transaction.return_value
    context.__aenter__, context.__aexit__ = AsyncMock(return_value=tx), AsyncMock(return_value=False)
    with patch("app.connectors.core.base.data_processor.data_source_entities_processor.notify_connector_permissions_changed", AsyncMock()):
        with pytest.raises(SourceAccountModeUnread):
            await remove(processor)
        removed = [edge["from_id"] for call in tx.batch_delete_edges.await_args_list for edge in call.args[0]]
        assert removed == (["u1"] if own_first else [])
        config.get_config = AsyncMock(return_value=None)      # read, and off: it goes through
        await remove(processor)
