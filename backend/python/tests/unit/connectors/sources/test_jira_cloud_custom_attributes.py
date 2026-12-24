"""The Jira Cloud sync registers custom fields as catalog attributes and, once records store values, keeps them on each ticket."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.record_index.stores import CATALOG_ROOT
from tests.support.config_double import bridge_cas
from tests.unit.connectors.sources.test_jira_cloud_connector import (
    _make_connector,
    _make_issue,
    _make_mock_response,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_CT = "com.atlassian.jira.plugin.system.customfieldtypes:"
FIELD_LIST = [
    {"id": "customfield_10016", "name": "Story point estimate", "custom": True,
     "schema": {"type": "number", "custom": _CT + "float"}},
    {"id": "customfield_10050", "name": "Support level", "custom": True,
     "schema": {"type": "option", "custom": _CT + "select"}},
    {"id": "customfield_10060", "name": "Notes", "custom": True, "schema": {"type": "string", "custom": _CT + "textarea"}},
]


def _connector(response: MagicMock) -> object:
    connector = _make_connector()
    connector.data_source = MagicMock()
    connector.data_source.get_fields = AsyncMock(return_value=response)
    connector._get_fresh_datasource = AsyncMock(return_value=connector.data_source)
    saved: dict[str, object] = {}

    async def set_config(key: str, value: object, *_: object, **__: object) -> bool:
        saved[key] = value
        return True

    async def compare_and_set_config(key: str, expected: object, value: object) -> bool:
        if saved.get(key) != expected:
            return False
        saved[key] = value
        return True

    async def create_config_if_absent(key: str, value: object, *_: object, **__: object) -> bool:
        if key in saved:
            return False
        saved[key] = value
        return True

    async def list_keys_in_directory(directory: str) -> list[str]:
        return [k for k in saved if k.startswith(directory)]

    async def get_config(key: str, *_: object, **__: object) -> object:
        return saved.get(key)

    async def delete_config(key: str) -> bool:
        return saved.pop(key, None) is not None

    async def update_config(key: str, mutate: Callable[[object], object], *_: object, **__: object) -> bool:
        updated = mutate(saved.get(key))
        saved[key] = await updated if inspect.isawaitable(updated) else updated
        return True

    connector.config_service.set_config = set_config
    connector.config_service.update_config = update_config
    connector.config_service.compare_and_set_config = compare_and_set_config
    connector.config_service.create_config_if_absent = create_config_if_absent
    connector.config_service.delete_config = delete_config
    connector.config_service.list_keys_in_directory = list_keys_in_directory
    connector.config_service.get_config = get_config
    bridge_cas(connector.config_service)  # its writes go through the set_config above
    connector.saved = saved  # type: ignore[attr-defined]
    return connector


@pytest.fixture
def values_written(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.models import entities

    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)


@pytest.mark.asyncio
async def test_until_values_are_written_the_fields_are_registered_but_no_issue_search_asks_for_them() -> None:
    # Each asked field is a field in every issue of every page: a first sync must not pay for values nothing keeps.
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    rows = connector.saved[f"{CATALOG_ROOT}/org-cov-1/conn-jira-cov/00000"]
    assert {r["label"] for r in rows} == {"Story point estimate", "Support level"}
    assert connector._attribute_fields == {}
    assert "customfield_10050" not in connector._issue_search_fields("10000")


@pytest.mark.asyncio
@pytest.mark.usefixtures("values_written")
async def test_custom_fields_are_registered_and_asked_for_with_every_issue() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    assert sorted(connector._attribute_fields) == ["customfield_10016", "customfield_10050"]
    rows = connector.saved[f"{CATALOG_ROOT}/org-cov-1/conn-jira-cov/00000"]
    assert {r["label"] for r in rows} == {"Story point estimate", "Support level"}


@pytest.mark.asyncio
async def test_a_transient_failure_reading_the_field_list_is_retried() -> None:
    import httpx

    connector = _connector(_make_mock_response(200, FIELD_LIST))
    connector.data_source.get_fields = AsyncMock(side_effect=[httpx.ConnectError("reset"), _make_mock_response(200, FIELD_LIST)])
    await connector._load_attribute_fields()
    rows = connector.saved[f"{CATALOG_ROOT}/org-cov-1/conn-jira-cov/00000"]
    assert {r["label"] for r in rows} == {"Story point estimate", "Support level"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("values_written")
async def test_an_issue_keeps_its_custom_field_values_by_catalog_key() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    issue = _make_issue()
    issue["fields"].update({"customfield_10016": 8, "customfield_10050": {"value": "Gold"}, "customfield_10060": "long"})
    data = connector._extract_issue_data(issue, {})
    assert data["source_attributes"] == {"conn-jira-cov/customfield_10016": 8, "conn-jira-cov/customfield_10050": "Gold"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("values_written")
@pytest.mark.parametrize("failure", ["http", "raises", "not_saved"])
async def test_a_field_list_that_cannot_be_read_or_saved_leaves_the_sync_without_attributes(failure: str) -> None:
    response = _make_mock_response(500 if failure == "http" else 200, FIELD_LIST)
    connector = _connector(response)
    if failure == "raises":
        connector.data_source.get_fields = AsyncMock(side_effect=ConnectionError("down"))
    if failure == "not_saved":
        connector.config_service.set_config = AsyncMock(return_value=False)
        connector.config_service.update_config = AsyncMock(return_value=False)
    connector._attribute_fields = {"stale": object()}
    await connector._load_attribute_fields()
    assert connector._attribute_fields == {}
    assert connector._extract_issue_data(_make_issue(), {})["source_attributes"] == {}


@pytest.mark.asyncio
@pytest.mark.usefixtures("values_written")
@pytest.mark.parametrize("payload", [
    {"errorMessages": ["rate limited"]}, None, "fields",
    [None], [1, "x"], [*FIELD_LIST[:1], None], [FIELD_LIST[0], ["customfield_10050"]],
])
async def test_a_field_list_that_is_not_a_list_of_objects_keeps_the_stored_catalog(payload: object) -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    stored = dict(connector.saved)
    assert stored[f"{CATALOG_ROOT}/org-cov-1/conn-jira-cov/00000"]

    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(200, payload))
    await connector._load_attribute_fields()
    assert connector.saved == stored
    assert connector._attribute_fields == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [[], [{"id": "summary", "name": "Summary", "custom": False}]])
async def test_a_field_list_of_objects_with_no_custom_field_empties_the_catalog(payload: list[object]) -> None:
    # A well-formed answer with no custom field is a site with none left: the stored pages go.
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    assert connector.saved[f"{CATALOG_ROOT}/org-cov-1/conn-jira-cov/00000"]

    response = _make_mock_response(200)
    response.json = MagicMock(return_value=payload)
    connector.data_source.get_fields = AsyncMock(return_value=response)
    await connector._load_attribute_fields()
    assert not [k for k in connector.saved if k.startswith(f"{CATALOG_ROOT}/")]
