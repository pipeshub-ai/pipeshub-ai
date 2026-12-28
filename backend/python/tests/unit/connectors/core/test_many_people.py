"""A source with thousands of people: they are linked in several transactions, and the members of a group are read with one statement.

The graph ends a transaction that runs too long. With everybody in one, a large source failed anew in every sync and nobody was linked.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j.exceptions import Neo4jError

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as module,
)
from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.models.entities import AppUser, AppUserGroup, User

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class _Store:
    """Transactions that keep what was written only when they end without an error. ``fails``: the ones that do not, by their number."""

    def __init__(self, fails: dict[int, Exception] | None = None) -> None:
        self.fails, self.opened = fails or {}, 0
        self.committed: list[tuple[str, list[str]]] = []

    @asynccontextmanager
    async def transaction(self, **_options: object) -> AsyncIterator[MagicMock]:
        self.opened += 1
        written: list[tuple[str, list[str]]] = []

        async def link(users: list[AppUser], _org_id: str) -> None:
            written.append(("people", [u.email for u in users]))

        yield MagicMock(batch_upsert_app_users=link, written=written)
        if self.opened in self.fails:
            raise self.fails[self.opened]
        self.committed += written


def _processor(store: object) -> module.DataSourceEntitiesProcessor:
    config = AsyncMock()
    config.get_config.return_value = None
    processor = module.DataSourceEntitiesProcessor(MagicMock(), store, config)
    processor.org_id = "org-1"
    processor.source_accounts = MagicMock()
    processor.source_accounts.return_value.before_link = AsyncMock(side_effect=_admitted)
    return processor


async def _admitted(_users: list[AppUser], write) -> bool:
    await write()
    return True


def _deadlock() -> Exception:
    return Neo4jError._hydrate_neo4j(code="Neo.TransientError.Transaction.DeadlockDetected", message="another connector links the same people")


def _with_accounts(processor: module.DataSourceEntitiesProcessor) -> None:
    async def upsert(tx: MagicMock, users: list[AppUser]) -> None:
        tx.written.append(("accounts", [u.email for u in users]))

    processor._account_graph = AsyncMock(return_value=MagicMock(upsert=upsert))
    processor._access_changed = AsyncMock()


def _people(n: int) -> list[AppUser]:
    return [AppUser(app_name=Connectors.SHAREPOINT_ONLINE, connector_id="conn-1", source_user_id=f"s{i}", email=f"P{i}@x.io", full_name=f"P {i}") for i in range(n)]


async def test_people_are_linked_in_parts_with_a_transaction_for_each(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_PEOPLE_PER_TRANSACTION", 2)
    store = _Store()

    await _processor(store).on_new_app_users(_people(5))

    assert store.committed == [("people", ["P0@x.io", "P1@x.io"]), ("people", ["P2@x.io", "P3@x.io"]), ("people", ["P4@x.io"])]


@pytest.mark.parametrize(("listed", "linked"), [("b a C A", "a A b C"), ("C A a B", "A a B C")])
async def test_people_are_linked_in_the_order_of_their_addresses(monkeypatch: pytest.MonkeyPatch, listed: str, linked: str) -> None:
    """Two connectors list the same people in different orders. Linked in those, each held somebody the other needed next, and a deadlock ended
    one of them in part after part. Two accounts with one address keep their order: the later one names the link."""
    monkeypatch.setattr(module, "_PEOPLE_PER_TRANSACTION", 2)
    store = _Store()
    people = [u.model_copy(update={"email": f"{name}@x.io"}) for u, name in zip(_people(4), listed.split(), strict=True)]

    await _processor(store).on_new_app_users(people)

    assert " ".join(email[0] for _, part in store.committed for email in part) == linked


async def test_a_failure_leaves_the_parts_before_it_and_the_next_sync_links_everybody(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_PEOPLE_PER_TRANSACTION", 2)
    store = _Store({2: RuntimeError("the graph went away")})
    processor = _processor(store)

    with pytest.raises(RuntimeError, match="the graph went away"):
        await processor.on_new_app_users(_people(5))
    assert store.committed == [("people", ["P0@x.io", "P1@x.io"])]

    await processor.on_new_app_users(_people(5))
    assert [email for _, part in store.committed[1:] for email in part] == [u.email for u in _people(5)]


@pytest.mark.parametrize("hit", [2, 4], ids=["the second part", "the accounts"])
async def test_a_deadlock_repeats_only_the_transaction_it_hit(monkeypatch: pytest.MonkeyPatch, hit: int) -> None:
    """Two connectors that link the same people meet in many parts. With the tries counted for the whole list, a long one ran out of them."""
    monkeypatch.setattr(module, "_PEOPLE_PER_TRANSACTION", 2)
    monkeypatch.setattr(graph_data_store, "_retry_delay", lambda _attempt: 0)
    store = _Store({hit: _deadlock()})
    processor = _processor(store)
    _with_accounts(processor)

    await processor.on_new_app_users(_people(5))

    everybody = [u.email for u in _people(5)]
    assert store.committed == [("people", everybody[:2]), ("people", everybody[2:4]), ("people", everybody[4:]), ("accounts", everybody)]
    assert store.opened == 5


async def test_a_part_that_never_gets_through_ends_the_call_after_its_own_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_PEOPLE_PER_TRANSACTION", 2)
    monkeypatch.setattr(graph_data_store, "_retry_delay", lambda _attempt: 0)
    store = _Store(dict.fromkeys(range(2, 100), _deadlock()))

    with pytest.raises(Neo4jError, match="another connector links the same people"):
        await _processor(store).on_new_app_users(_people(5))

    assert store.committed == [("people", ["P0@x.io", "P1@x.io"])]
    assert store.opened == 1 + graph_data_store._RETRY_ATTEMPTS


async def test_source_accounts_are_written_together_once_everybody_is_linked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two accounts with one address link nobody. Seen in different transactions, the first one would hold the address until the second came."""
    monkeypatch.setattr(module, "_PEOPLE_PER_TRANSACTION", 2)
    store = _Store()
    processor = _processor(store)
    _with_accounts(processor)

    await processor.on_new_app_users(_people(3))

    assert store.committed == [("people", ["P0@x.io", "P1@x.io"]), ("people", ["P2@x.io"]), ("accounts", ["P0@x.io", "P1@x.io", "P2@x.io"])]
    processor._access_changed.assert_awaited_once_with(["conn-1"])


async def test_the_members_of_a_group_are_read_with_one_statement() -> None:
    graph = AsyncMock()
    graph.get_user_group_by_external_id.return_value = None
    graph.get_users_by_emails.side_effect = lambda emails, **_: {e: User(id=f"user-{e}", email=e, org_id="org-1") for e in emails}
    processor = _processor(MagicMock())
    processor.source_accounts.return_value.ensure_loaded = AsyncMock()
    group = AppUserGroup(app_name=Connectors.SHAREPOINT_ONLINE, connector_id="conn-1", source_user_group_id="g-1", name="Everybody")

    await processor._write_user_group(GraphTransactionStore(graph, "txn-1"), group, _people(300), replace_members=True)

    graph.get_users_by_emails.assert_awaited_once()
    graph.get_user_by_email.assert_not_awaited()
    (edges,), written = graph.batch_create_edges.await_args.args[:1], graph.batch_create_edges.await_args.kwargs
    assert written["collection"] == CollectionNames.PERMISSION.value
    assert [e["from_id"] for e in edges] == [f"user-p{i}@x.io" for i in range(300)]


@pytest.mark.parametrize("stored", [3, 1, 0], ids=["all", "one", "none"])
async def test_only_members_without_an_account_node_are_read_by_address(stored: int) -> None:
    """Where the source accounts are kept as nodes, a membership is written on the account: that person need not be looked up."""
    graph = AsyncMock()
    graph.get_user_group_by_external_id.return_value = None
    graph.get_users_by_emails.side_effect = lambda emails, **_: {e: User(id=f"user-{e}", email=e, org_id="org-1") for e in emails}
    processor = _processor(MagicMock())
    processor.source_accounts.return_value.ensure_loaded = AsyncMock()

    async def principal(_tx: object, source_id: str) -> tuple[str, str] | None:
        return (f"account-{source_id}", "sourceAccounts") if int(source_id[1:]) < stored else None

    processor._account_graph = AsyncMock(return_value=MagicMock(principal=principal))
    group = AppUserGroup(app_name=Connectors.SHAREPOINT_ONLINE, connector_id="conn-1", source_user_group_id="g-1", name="Everybody")

    await processor._write_user_group(GraphTransactionStore(graph, "txn-1"), group, _people(3), replace_members=True)

    read = [sorted(call.args[0]) for call in graph.get_users_by_emails.await_args_list]
    assert read == ([[f"p{i}@x.io" for i in range(stored, 3)]] if stored < 3 else [])
    assert [e["from_id"] for e in graph.batch_create_edges.await_args.args[0]] == [f"account-s{i}" if i < stored else f"user-p{i}@x.io" for i in range(3)]
