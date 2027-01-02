"""Reading a Confluence page's labels from a v1 ``metadata.labels`` expansion, and the WebpageRecord that carries them."""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models.entities import RecordType, WebpageRecord
from app.models.page_labels import (
    PAGE_LABEL_MAX_LENGTH,
    PAGE_LABELS_STORED_MAX,
    PageLabelsRead,
    read_page_labels,
)


def _item(*labels: tuple[str, str], limit: Any = 200, more: bool = False, **block: Any) -> dict[str, Any]:  # noqa: ANN401
    page: dict[str, Any] = {"results": [{"id": n, "name": n, "prefix": p, "label": n} for p, n in labels],
                            "start": 0, "limit": limit, "size": len(labels), "_links": {"next": "/x?start=2"} if more else {}}
    return {"id": "1", "metadata": {"labels": {**page, **block}}}


def g(*names: str) -> tuple[tuple[str, str], ...]:
    return tuple(("global", n) for n in names)


@pytest.mark.parametrize(("item", "read"), [
    pytest.param({"id": "1"}, PageLabelsRead(asked=False, labels=None), id="not-asked"),
    pytest.param({"id": "1", "metadata": {}}, PageLabelsRead(asked=False, labels=None), id="no-label-block"),
    pytest.param(_item(), PageLabelsRead(asked=True, labels=[]), id="none"),
    pytest.param(_item(*g("ops", "ops", "Release-Notes")), PageLabelsRead(asked=True, labels=["ops", "Release-Notes"]), id="deduped"),
    pytest.param(_item(("my", "todo"), ("team", "ours"), *g("ops")), PageLabelsRead(asked=True, labels=["ops"]), id="global-only"),
    pytest.param(_item(*g("a", "b"), more=True), PageLabelsRead(asked=True, labels=None), id="more-follow"),
    pytest.param(_item(*g("a", "b"), limit=2), PageLabelsRead(asked=True, labels=None), id="full-page"),
    pytest.param(_item(*g("a")) | {"metadata": {"labels": {"results": "x"}}}, PageLabelsRead(asked=True, labels=None), id="not-a-list"),
    pytest.param(_item(*g("a", "b"), limit=None, size=3), PageLabelsRead(asked=True, labels=None), id="size-says-more"),
    pytest.param(_item(*g("a"), limit=None, size=None), PageLabelsRead(asked=True, labels=None), id="no-size"),
    pytest.param(_item(*g("a"), limit=None, size="1"), PageLabelsRead(asked=True, labels=None), id="size-not-an-int"),
    pytest.param(_item(*g("a"), limit=None), PageLabelsRead(asked=True, labels=["a"]), id="no-limit-size-matches"),
    pytest.param(_item(*g("a" * (PAGE_LABEL_MAX_LENGTH + 1))), PageLabelsRead(asked=True, labels=None), id="too-long"),
    pytest.param(_item(*g("")), PageLabelsRead(asked=True, labels=None), id="empty-name"),
    pytest.param(_item(*g(*(f"l{i}" for i in range(PAGE_LABELS_STORED_MAX + 1))), limit=500),
                 PageLabelsRead(asked=True, labels=None), id="more-than-stored"),
])
def test_read_page_labels(item: dict[str, Any], read: PageLabelsRead) -> None:
    assert read_page_labels(item) == read


READ_AT = 1_767_225_600_000
_UNSET: Any = object()


def _page(labels: list[str] | None, read_at: Any = _UNSET) -> WebpageRecord:  # noqa: ANN401
    stamp = (READ_AT if labels is not None else None) if read_at is _UNSET else read_at
    return WebpageRecord(org_id="o", record_name="p", record_type=RecordType.CONFLUENCE_PAGE, external_record_id="1",
                         version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.CONFLUENCE, connector_id="c",
                         labels=labels, labels_read_at=stamp)


def test_a_page_writes_labels_only_when_they_were_read_and_always_with_their_read_time() -> None:
    assert not {"labels", "labelsReadAt"} & set(_page(None).to_arango_record())
    assert _page([]).to_arango_record() | {"_key": None} == {"_key": None, "orgId": "o", "labels": [], "labelsReadAt": READ_AT}
    assert _page(["ops"]).to_arango_record()["labels"] == ["ops"]
    assert _page(["ops"]).to_arango_record()["labelsReadAt"] == READ_AT


@pytest.mark.parametrize(("labels", "read_at"), [(["ops"], None), (None, READ_AT), (["ops"], -1), (["ops"], 1.5)])
def test_a_webpage_record_refuses_labels_without_their_read_time_and_the_reverse(labels: Any, read_at: Any) -> None:  # noqa: ANN401
    with pytest.raises(ValueError):
        _page(labels, read_at)


def test_a_stored_page_reads_its_labels_back_and_none_stored_stays_unknown() -> None:
    record_doc = {**_page(None).to_arango_base_record(), "id": "r1"}
    back = WebpageRecord.from_arango_record({"labels": ["ops"], "labelsReadAt": READ_AT}, record_doc)
    assert (back.labels, back.labels_read_at) == (["ops"], READ_AT)
    assert WebpageRecord.from_arango_record({}, record_doc).labels is None
    assert WebpageRecord.from_arango_record({"labels": "ops", "labelsReadAt": READ_AT}, record_doc).labels is None


@pytest.mark.parametrize("read_at", [None, "2027-01-01", True, -1])
def test_a_stored_list_without_a_read_time_loads_as_not_known(read_at: Any) -> None:  # noqa: ANN401
    """So a save of the record read back writes neither, rather than the list without its age."""
    record_doc = {**_page(None).to_arango_base_record(), "id": "r1"}
    back = WebpageRecord.from_arango_record({"labels": ["ops"], "labelsReadAt": read_at}, record_doc)
    assert (back.labels, back.labels_read_at) == (None, None)
    assert not {"labels", "labelsReadAt"} & set(back.to_arango_record())


@pytest.mark.parametrize("labels", [[""], ["x" * 256], [f"l{i}" for i in range(PAGE_LABELS_STORED_MAX + 1)]])
def test_a_webpage_record_refuses_labels_outside_the_rule(labels: list[str]) -> None:
    with pytest.raises(ValueError, match="outside the webpages rule"):
        _page(labels)


def test_a_webpage_record_keeps_each_label_once_in_order() -> None:
    assert _page(["b", "a", "b"]).labels == ["b", "a"]
