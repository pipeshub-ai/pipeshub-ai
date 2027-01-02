"""A list price somebody may not see any more leaves the store before the products are read."""
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from tests.support.trash_store import TrashStore
from tests.unit.connectors.sources.test_salesforce_field_security import (
    PRODUCT,
    _linked,
)
from tests.unit.connectors.sources.test_salesforce_hidden_values import _Indexed


@pytest.mark.parametrize("closed", ["the right", "the standard price book"])
async def test_price_goes_from_the_store_though_the_products_cannot_be_read(monkeypatch: pytest.MonkeyPatch, closed: str) -> None:
    monkeypatch.setattr(TrashStore, "filter_linked_record_ids", _linked, raising=False)
    world = _Indexed()
    world.connector._fetch_standard_pricebook_prices = AsyncMock(return_value={PRODUCT: 99.5})
    await world.sync_and_index()
    assert world.stored(PRODUCT)["listPrice"] == 99.5, "stored at first"
    if closed == "the right":
        world.org.sets["support"].reads.discard("Pricebook2")
    else:
        world.org.sharing["Pricebook2"] = "Private"
    world.org.refused = {"Product2": (503, "SERVER_UNAVAILABLE")}
    with pytest.raises(IncompleteSyncError):
        await world.connector.run_sync()
    assert world.stored(PRODUCT).get("listPrice") is None, "the old price is still stored"
    world.org.refused = {}
    world.org.sets["support"].reads.add("Pricebook2")
    world.org.sharing["Pricebook2"] = "ReadSelect"
    await world.sync_and_index()
    assert world.stored(PRODUCT)["listPrice"] == 99.5, "back"
