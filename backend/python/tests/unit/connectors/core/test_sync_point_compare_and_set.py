"""The sync point's compare-and-set, from ``SyncPoint`` down to the graph provider."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.connectors.core.base.sync_point.sync_point import SyncDataPointType, SyncPoint
from tests.unit.connectors.core.test_data_store import ConcreteTransactionStore


def _sync_point() -> tuple[SyncPoint, AsyncMock]:
    provider = MagicMock()
    tx_store = AsyncMock()
    provider.transaction.return_value.__aenter__ = AsyncMock(return_value=tx_store)
    provider.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    with patch.dict("os.environ", {"SECRET_KEY": "a15eda32c58cabed8dc05935e8ee139cd6986a170c5bd5e6b33fdc38c0bd04b1"}):
        return SyncPoint("conn-1", "org-1", SyncDataPointType.RECORDS, provider), tx_store


@pytest.mark.parametrize("applied", [True, False])
async def test_the_sync_point_asks_the_store_with_the_full_key_and_returns_its_answer(applied: bool) -> None:
    sp, tx_store = _sync_point()
    tx_store.update_sync_point_if.return_value = applied

    assert await sp.update_sync_point_if("k", {"rev": 3}, {"rev": 4, "s": "{}"}) is applied

    tx_store.update_sync_point_if.assert_awaited_once_with("org-1/conn-1/records/k", {"rev": 3}, {"rev": 4, "s": "{}"})


async def test_the_graph_store_calls_the_providers_compare_and_set_on_the_sync_point_collection() -> None:
    provider = MagicMock()
    provider.update_sync_point_if = AsyncMock(return_value=True)

    assert await GraphTransactionStore(provider, "txn-1").update_sync_point_if("key", {"rev": None}, {"rev": 1}) is True

    provider.update_sync_point_if.assert_awaited_once_with("key", {"rev": None}, {"rev": 1}, collection=CollectionNames.SYNC_POINTS.value)


async def test_a_store_without_a_compare_and_set_refuses_instead_of_writing_blind() -> None:
    with pytest.raises(NotImplementedError):
        await ConcreteTransactionStore().update_sync_point_if("key", {"rev": 1}, {"rev": 2})
