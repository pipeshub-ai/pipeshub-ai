"""The root of a connection limited below app level lists what the limit names, each row with its source link
only when the record shows it."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.api import router
from app.modules.retrieval.selection_scope import NamedNode

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("setting", "shown"), [(True, False), ("yes", False), (False, True), (None, True)])
async def test_a_named_row_carries_a_source_link_only_when_the_record_shows_it(setting: object, shown: bool) -> None:
    from app.models.entities import remember_app_types

    remember_app_types({"s3-app": "S3"})       # the record's app, as the store holds it (the link rule reads it)
    doc = {"recordName": "item.pdf", "recordType": "FILE", "webUrl": "https://console.example.com/bucket/item.pdf",
           "connectorName": "S3", "connectorId": "s3-app"}
    if setting is not None:
        doc["hideWeburl"] = setting
    named = [NamedNode(key="records", id="rec-1", doc=doc)]
    with patch.object(router, "named_inside_connection", AsyncMock(return_value=named)):
        view = await router._named_root_view(
            SimpleNamespace(state=SimpleNamespace(user={})), object(), "org-1", "user-1", page=1, limit=10, node_types=None, created_at=None, updated_at=None,
        )

    [row] = view.rows
    assert row.web_url == ("https://console.example.com/bucket/item.pdf" if shown else None)
