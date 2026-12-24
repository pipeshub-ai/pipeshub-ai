"""A deal's header lists the products its reader can open, on every way a record's text is built."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.retrieval.context.builder import KnowledgeContextBuilder
from app.services.graph_db.interface.graph_db_provider import (
    AccessCheck,
    PermissionVerificationUnavailableError,
)
from app.utils.chat_helpers import get_record
from app.utils.fetch_full_record import _fetch_multiple_records_impl
from harness_core.knowledge.publications import ReadGrant

if TYPE_CHECKING:
    from collections.abc import Iterable

ORG = "org-1"
PRODUCTS = {"p-one": "Alpha crane", "p-two": "Beta winch", "p-stub": "Gamma stub", "p-foreign": "Delta foreign"}
DEAL = {
    "_key": "deal-1", "orgId": ORG, "recordName": "Harbour deal", "recordType": "DEAL", "externalRecordId": "ext-1",
    "version": 1, "origin": "CONNECTOR", "connectorName": "SALESFORCE", "connectorId": "sf-1", "mimeType": "text/markdown",
    "virtualRecordId": "vr-deal", "indexingStatus": "COMPLETED",
}


def _edge(product: str, price: float, *, arango: bool) -> dict[str, Any]:
    ends = {"_from": f"records/{product}"} if arango else {"from_collection": "records", "from_id": product}
    return {**ends, "quantities": [3], "unitPrices": [price], "totalPrices": [price * 3], "isDeletedFlags": [False]}


def _config() -> MagicMock:
    return MagicMock(get_config=AsyncMock(side_effect=lambda _key, default=None, **_kwargs: default))


def _graph(opens: dict[str, set[str]], edges: Iterable[dict[str, Any]] | None = None) -> MagicMock:
    """A graph whose access check answers per user and organization: ``opens`` is user id -> what they may open."""
    provider = MagicMock()
    provider.config_service = _config()
    sold = list(edges) if edges is not None else [
        _edge(pid, 10.5 + i, arango=i % 2 == 0) for i, pid in enumerate(PRODUCTS)]

    async def user_of(user_id: str, **_kwargs: object) -> dict[str, str] | None:
        return {"_key": user_id} if user_id in opens else None

    async def check(user_key: str, org_id: str, *, node_ids: Iterable[str] = (), **_kwargs: object) -> AccessCheck:
        ids = set(node_ids) & (opens[user_key] if org_id == ORG else set())
        return AccessCheck(node_ids=frozenset(ids), placeholder_ids=frozenset(ids & {"p-stub"}))

    async def edges_to(node_id: str, edge_collection: str, **_kwargs: object) -> list[dict[str, Any]]:
        return sold if (node_id, edge_collection) == ("records/deal-1", "soldIn") else []

    async def document(document_key: str, collection: str, **_kwargs: object) -> dict[str, Any] | None:
        if collection != "records":
            return {"_key": document_key, "name": "Harbour deal"}
        return dict(DEAL) if document_key == "deal-1" else {"_key": document_key, "recordName": PRODUCTS[document_key]}

    provider.get_user_by_user_id = AsyncMock(side_effect=user_of)
    provider.check_access = AsyncMock(side_effect=check)
    provider.get_edges_to_node = AsyncMock(side_effect=edges_to)
    provider.get_document = AsyncMock(side_effect=document)
    provider.get_nodes_by_field_in = AsyncMock(return_value=[])
    return provider


def _stored() -> dict[str, Any]:
    text = {"id": "b0", "index": 0, "type": "text", "format": "txt", "data": "Harbour terms", "citation_metadata": None}
    return {"id": "deal-1", "virtual_record_id": "vr-deal", "semantic_metadata": {},
            "block_containers": {"blocks": [text], "block_groups": []}}


def _blob() -> MagicMock:
    return MagicMock(
        config_service=_config(),
        get_record_from_storage=AsyncMock(side_effect=lambda *_, **__: _stored()),
        get_document_ids_by_virtual_record_ids=AsyncMock(return_value={}),
    )


async def _header(provider: MagicMock, user_id: str | None, org_id: str = ORG) -> str:
    out: dict[str, Any] = {}
    await get_record("vr-deal", out, _blob(), org_id, {"vr-deal": dict(DEAL)}, provider, user_id=user_id)
    header = out["vr-deal"]["context_metadata"]
    assert "Harbour deal" in header, "the deal itself is always described"
    return header


def _named(header: str) -> set[str]:
    return {pid for pid, name in PRODUCTS.items() if pid in header or name in header}


async def test_every_product_the_reader_can_open_is_listed_with_its_price() -> None:
    provider = _graph({"ann": {"p-one", "p-two"}}, [_edge("p-one", 10.5, arango=True), _edge("p-two", 11.5, arango=False)])
    header = await _header(provider, "ann")
    assert "* [1] from records/p-one; product: Alpha crane; qty: 3; unitPrice: 10.5" in header
    assert "product: Beta winch; qty: 3; unitPrice: 11.5" in header
    assert provider.check_access.await_count == 1, "all products are asked for at once"


async def test_a_closed_product_loses_its_whole_line_and_leaves_no_trace() -> None:
    provider = _graph({"ann": {"p-two"}})
    header = await _header(provider, "ann")
    assert _named(header) == {"p-two"}
    assert "10.5" not in header
    assert "* [1] " in header.split("Products in this deal:")[1]
    assert "* [2] " not in header
    read = {c.kwargs.get("document_key") or c.args[0] for c in provider.get_document.await_args_list}
    assert not read & {"p-one", "p-foreign", "p-stub"}, "a closed product's document is not read"


async def test_a_reader_of_no_product_gets_the_header_of_a_deal_that_has_none() -> None:
    closed = await _header(_graph({"ann": set()}), "ann")
    without = await _header(_graph({"ann": set()}, []), "ann")
    assert _named(closed) == set()
    assert closed == without


async def test_a_product_not_synced_yet_is_not_listed() -> None:
    assert _named(await _header(_graph({"ann": {"p-stub", "p-one"}}), "ann")) == {"p-one"}


@pytest.mark.parametrize("user_id", [None, "", "removed-user"])
async def test_without_a_known_reader_no_product_is_listed(user_id: str | None) -> None:
    assert _named(await _header(_graph({"ann": set(PRODUCTS)}), user_id)) == set()


@pytest.mark.parametrize("org_id", ["org-2", ""])
async def test_the_products_are_judged_in_the_organization_asked_for(org_id: str) -> None:
    assert _named(await _header(_graph({"ann": set(PRODUCTS)}), "ann", org_id)) == set()


@pytest.mark.parametrize("failing", ["check_access", "get_user_by_user_id"])
@pytest.mark.parametrize("error", [PermissionVerificationUnavailableError(), RuntimeError("down")])
async def test_when_the_check_fails_the_deal_is_read_without_products(failing: str, error: Exception) -> None:
    provider = _graph({"ann": set(PRODUCTS)})
    getattr(provider, failing).side_effect = error
    assert _named(await _header(provider, "ann")) == set()


async def test_two_readers_of_one_stored_record_each_get_their_own_header() -> None:
    provider, blob = _graph({"ann": {"p-one"}, "bob": {"p-two"}}), _blob()
    stored = _stored()
    blob.get_record_from_storage = AsyncMock(side_effect=lambda *_, **__: dict(stored))  # as the store hands out its cached record
    runs: dict[str, dict[str, Any]] = {"ann": {}, "bob": {}}
    for user_id, records in runs.items():
        await get_record("vr-deal", records, blob, ORG, {"vr-deal": dict(DEAL)}, provider, user_id=user_id)
    assert _named(runs["ann"]["vr-deal"]["context_metadata"]) == {"p-one"}
    assert _named(runs["bob"]["vr-deal"]["context_metadata"]) == {"p-two"}
    assert "context_metadata" not in stored


async def test_a_search_reads_the_deal_for_the_person_who_searches() -> None:
    hits = [{"content": "Harbour terms", "score": 0.9,
             "metadata": {"virtualRecordId": "vr-deal", "blockIndex": 0, "isBlockGroup": False}}]
    builder = KnowledgeContextBuilder(
        blob_store=_blob(), graph_provider=_graph({"ann": {"p-one"}}), org_id=ORG, user_id="ann",
    )
    module = "app.modules.retrieval.context.builder"
    with patch(f"{module}.enrich_records_with_graph_context", AsyncMock()), \
            patch(f"{module}.enrich_records_with_address_links", AsyncMock()):
        knowledge = await builder.build(hits, {"vr-deal": dict(DEAL)}, is_multimodal_llm=False)
    assert _named(knowledge.virtual_record_id_to_result["vr-deal"]["context_metadata"]) == {"p-one"}


async def test_reading_the_record_lists_the_products_its_reader_can_open() -> None:
    gate = MagicMock(decide_grants=AsyncMock(return_value={"deal-1": ReadGrant("own")}))
    with patch("app.utils.fetch_full_record.enrich_read_records_with_address_links", AsyncMock()):
        result = await _fetch_multiple_records_impl(
            ["deal-1"], {}, graph_provider=_graph({"ann": {"p-one"}}), blob_store=_blob(), org_id=ORG, user_id="ann", gate=gate)
    assert result["ok"] is True, result
    assert _named(result["records"][0]["context_metadata"]) == {"p-one"}
