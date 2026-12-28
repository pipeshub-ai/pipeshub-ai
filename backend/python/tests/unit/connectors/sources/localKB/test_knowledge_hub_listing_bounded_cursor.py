"""A bounded cursor and the listing extension key it may carry: with no extension the key is refused, as before it was a carried key."""
from __future__ import annotations

import base64
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.connectors.sources.localKB.api import knowledge_hub_router
from app.connectors.sources.localKB.api.knowledge_hub_router import _handle_get_nodes
from app.connectors.sources.localKB.handlers.kh_bounded import (
    bound_key,
    encode_bounded_cursor,
)

BASE: dict[str, Any] = {
    "parent_id": None, "parent_type": None, "only_containers": False, "page": 1, "limit": 50,
    "sort_by": "name", "sort_order": "asc", "q": None, "node_types": None, "record_types": None,
    "origins": None, "connector_ids": None, "indexing_status": None, "created_at": None,
    "updated_at": None, "size": None, "flattened": None, "include": None, "cursor": None,
}


def _request() -> MagicMock:
    r = MagicMock()
    r.state.user = {"userId": "user-1", "orgId": "org-1", "role": "member"}
    r.app.state.graph_provider = MagicMock()
    r.query_params = {}
    return r


def _service() -> AsyncMock:
    s = AsyncMock()
    res = MagicMock()
    res.success, res.items, res.breadcrumbs, res.parentNode, res.typed_records = True, [], None, None, None
    s.get_nodes.return_value = res
    s.cursor_ext.return_value = None
    return s


@pytest.fixture(autouse=True)
def _no_outside(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(knowledge_hub_router, "ids_outside_connection", AsyncMock(return_value=set()))


async def test_bounded_cursor_with_listing_ext_and_no_listing_is_a_400() -> None:
    """An edited bounded cursor naming listing_ext, with the no-op listing, is refused and echoes nothing."""
    # Hand-built, as an edited token would be.
    raw = json.dumps({"m": "browse", "n": 0, "f": {"listing_ext": "zz"}, "b": bound_key(None)}, separators=(",", ":"))
    token = "lim1." + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    service = _service()
    with pytest.raises(HTTPException) as refused:
        await _handle_get_nodes(request=_request(), knowledge_hub_service=service, **{**BASE, "cursor": token})
    assert refused.value.status_code == 400
    assert "zz" not in str(refused.value.detail)
    service.get_nodes.assert_not_awaited()


async def test_plain_bounded_cursor_still_pages() -> None:
    """A plain bounded cursor (no listing key) pages as before and passes no listing arguments."""
    token = encode_bounded_cursor("browse", 0, params={"q": "ab"}, bound=bound_key(None))
    service = _service()
    await _handle_get_nodes(request=_request(), knowledge_hub_service=service, **{**BASE, "cursor": token})
    assert service.get_nodes.await_args.kwargs["q"] == "ab"
    assert not {"listing", "ext", "outer_ext"} & set(service.get_nodes.await_args.kwargs)
