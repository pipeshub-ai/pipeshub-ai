"""The Jira Cloud sync registers custom fields as catalog attributes and, once records store values, keeps them on each ticket."""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeDefinition, Visibility
from tests.support.config_double import bridge_cas
from tests.support.deferred_cancels import cancel_and_wait, deferred_cancels
from tests.support.log_capture import failure_line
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


async def _labels(connector: object) -> set[str]:
    loaded = await GenerationalCatalogStore(connector.config_service).load_scope("org-cov-1", "conn-jira-cov")  # type: ignore[attr-defined]
    return {d.label for d in loaded}


async def _stored(connector: object) -> tuple[AttributeDefinition, ...]:
    return await GenerationalCatalogStore(connector.config_service).load_scope("org-cov-1", "conn-jira-cov")  # type: ignore[attr-defined]


def _unconfirmed(stored: tuple[AttributeDefinition, ...], before: tuple[AttributeDefinition, ...]) -> bool:
    """The fields stored before, each kept with its chunk and status, every one restricted."""
    return (bool(before) and sorted((d.key, d.values_chunk, d.status) for d in stored)
            == sorted((d.key, d.values_chunk, d.status) for d in before)
            and all(d.visibility is Visibility.RESTRICTED and d.fails_closed for d in stored))


@pytest.fixture
def values_written(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.models import entities

    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))


@pytest.mark.asyncio
async def test_until_values_are_written_the_fields_are_registered_but_no_issue_search_asks_for_them() -> None:
    # Each asked field is a field in every issue of every page: a first sync must not pay for values nothing keeps.
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    assert await _labels(connector) == {"Story point estimate", "Support level"}
    assert connector._attribute_fields == {}
    assert "customfield_10050" not in connector._issue_search_fields("10000")


@pytest.mark.asyncio
async def test_every_other_connector_on_the_writers_list_leaves_jira_fields_unasked(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.models import entities

    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset(Connectors) - {Connectors.JIRA})
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    assert connector._attribute_fields == {}
    assert "customfield_10050" not in connector._issue_search_fields("10000")


@pytest.mark.asyncio
@pytest.mark.usefixtures("values_written")
async def test_custom_fields_are_registered_and_asked_for_with_every_issue() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    assert sorted(connector._attribute_fields) == ["customfield_10016", "customfield_10050"]
    assert await _labels(connector) == {"Story point estimate", "Support level"}


@pytest.mark.asyncio
async def test_a_transient_failure_reading_the_field_list_is_retried() -> None:
    import httpx

    connector = _connector(_make_mock_response(200, FIELD_LIST))
    connector.data_source.get_fields = AsyncMock(side_effect=[httpx.ConnectError("reset"), _make_mock_response(200, FIELD_LIST)])
    await connector._load_attribute_fields()
    assert await _labels(connector) == {"Story point estimate", "Support level"}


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
        connector.config_service.create_config_if_absent = AsyncMock(return_value=False)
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
async def test_a_field_list_that_is_not_a_list_of_objects_keeps_the_stored_fields_restricted(payload: object) -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    before = await _stored(connector)
    await connector._read_attribute_scope_generation()  # the next run starts
    assert await _labels(connector)

    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(200, payload))
    await connector._load_attribute_fields()
    assert _unconfirmed(await _stored(connector), before)
    assert connector._attribute_fields == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [[], [{"id": "summary", "name": "Summary", "custom": False}]])
async def test_a_field_list_of_objects_with_no_custom_field_empties_the_catalog(payload: list[object]) -> None:
    # A well-formed answer with no custom field is a site with none left: the catalog empties.
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    assert await _labels(connector)

    response = _make_mock_response(200)
    response.json = MagicMock(return_value=payload)
    connector.data_source.get_fields = AsyncMock(return_value=response)
    await connector._load_attribute_fields()
    assert await _labels(connector) == set()


# A field Jira restricted since moves no issue: a run that did not read the field list in full must not keep serving
# the values issues already hold under the visibility stored before.

@pytest.mark.asyncio
@pytest.mark.usefixtures("values_written")
@pytest.mark.parametrize("failure", ["http", "raises", "not_a_list", "not_objects", "store_down"])
async def test_a_field_list_read_that_fails_serves_no_field_under_its_old_visibility(failure: str) -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    before = await _stored(connector)
    await connector._read_attribute_scope_generation()  # the next run starts
    assert any(d.visibility is not Visibility.RESTRICTED for d in before)

    connector.data_source.get_fields = AsyncMock(return_value={
        "http": _make_mock_response(500, FIELD_LIST),
        "raises": None,
        "not_a_list": _make_mock_response(200, {"errorMessages": ["x"]}),
        "not_objects": _make_mock_response(200, [None]),
        "store_down": _make_mock_response(200, FIELD_LIST),
    }[failure])
    if failure == "raises":
        connector.data_source.get_fields = AsyncMock(side_effect=ConnectionError("down"))
    if failure == "store_down":
        kit = connector._attribute_kit()
        connector._attribute_kit = MagicMock(return_value=MagicMock(
            register=AsyncMock(side_effect=ConnectionError("store down")), restrict_stored=kit.restrict_stored))
    await connector._load_attribute_fields()
    assert not connector._attribute_fields_read
    assert _unconfirmed(await _stored(connector), before)


@pytest.mark.asyncio
async def test_the_next_field_list_read_in_full_gives_each_field_its_visibility_again() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    stored = await _stored(connector)
    before = {d.key: d.visibility for d in stored}
    await connector._read_attribute_scope_generation()  # the next run starts
    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(500, FIELD_LIST))
    await connector._load_attribute_fields()
    assert _unconfirmed(await _stored(connector), stored)
    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    assert {d.key: d.visibility for d in await _stored(connector)} == before


def _stops_before_the_field_list(connector: object, error: Exception) -> None:
    connector.drop_authenticator_link_if_listed = AsyncMock()  # type: ignore[attr-defined]
    connector.data_entities_processor.withdraw_team_app_edge = AsyncMock()  # type: ignore[attr-defined]
    connector._stop_if_signed_out = AsyncMock(side_effect=error)  # type: ignore[attr-defined]
    connector._notify_if_signed_out = AsyncMock(return_value=False)  # type: ignore[attr-defined]
    connector.notify = AsyncMock()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_run_that_stops_before_the_field_list_restricts_every_stored_field() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    before = await _stored(connector)
    _stops_before_the_field_list(connector, RuntimeError("users down"))

    with pytest.raises(RuntimeError, match="users down"):
        await connector.run_sync()

    connector.data_source.get_fields.assert_awaited_once()  # only the seeding read above
    assert _unconfirmed(await _stored(connector), before)


@pytest.mark.asyncio
async def test_a_run_with_no_users_to_sync_for_restricts_every_stored_field() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    before = await _stored(connector)
    _stops_before_the_field_list(connector, None)  # type: ignore[arg-type]
    connector._stop_if_signed_out = AsyncMock()
    connector.data_entities_processor.get_all_active_users = AsyncMock(return_value=[])
    with patch("app.connectors.sources.atlassian.jira_cloud.connector.load_connector_filters",
               new_callable=AsyncMock, return_value=(None, None)):
        await connector.run_sync()
    assert _unconfirmed(await _stored(connector), before)


@pytest.mark.asyncio
async def test_a_restrict_that_fails_is_logged_and_the_run_keeps_its_own_error(caplog: pytest.LogCaptureFixture) -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    connector.logger = logging.getLogger("test.jira.restrict")
    _stops_before_the_field_list(connector, RuntimeError("users down"))
    connector._attribute_kit = MagicMock(return_value=MagicMock(
        scope_generation=AsyncMock(return_value=""), restrict_stored=AsyncMock(side_effect=ConnectionError("store down"))))

    with caplog.at_level(logging.DEBUG, logger="test.jira.restrict"), pytest.raises(RuntimeError, match="users down"):
        await connector.run_sync()

    failure_line(caplog.records, "jira.custom_fields.restrict_failed", "unavailable", logging.WARNING, "store down")


# A stop cancels the run: CancelledError passes every ``except Exception``, so only run_sync's finally can restrict.

@pytest.mark.asyncio
@pytest.mark.parametrize("at", ["field_list", "register"])
async def test_a_run_cancelled_inside_the_field_list_pass_restricts_every_stored_field(at: str) -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    before = await _stored(connector)
    if at == "field_list":
        connector.data_source.get_fields = AsyncMock(side_effect=asyncio.CancelledError())
    else:
        kit = connector._attribute_kit()
        connector._attribute_kit = MagicMock(return_value=MagicMock(
            register=AsyncMock(side_effect=asyncio.CancelledError()), scope_generation=kit.scope_generation,
            restrict_stored=kit.restrict_stored))

    async def cancelled_inside_the_pass() -> None:
        await connector._load_attribute_fields()

    _stops_before_the_field_list(connector, RuntimeError("unused"))
    connector._stop_if_signed_out = cancelled_inside_the_pass
    with pytest.raises(asyncio.CancelledError):
        await connector.run_sync()

    assert _unconfirmed(await _stored(connector), before)


@pytest.mark.asyncio
async def test_repeated_cancels_during_the_finally_restrict_wait_for_it_and_skip_no_cleanup() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    before = await _stored(connector)
    kit = connector._attribute_kit()
    entered, release, restricted = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def gated(*args: object, **kwargs: object) -> int:
        entered.set()
        await release.wait()
        opened = await kit.restrict_stored(*args, **kwargs)
        restricted.set()
        return opened

    connector._attribute_kit = MagicMock(return_value=MagicMock(scope_generation=kit.scope_generation,
                                                                restrict_stored=gated))
    _stops_before_the_field_list(connector, asyncio.CancelledError())
    connector._stop_values_passes = AsyncMock()
    run = asyncio.ensure_future(connector.run_sync())
    await asyncio.wait_for(entered.wait(), timeout=5)
    with deferred_cancels() as deferred:
        for _ in range(3):
            await cancel_and_wait(run, deferred)
    # The runner releases the lease once run_sync ends: until the restriction ended, the run must not have.
    assert not run.done()
    connector._stop_values_passes.assert_not_awaited()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, timeout=5)
    assert restricted.is_set()
    connector._stop_values_passes.assert_awaited_once()
    assert _unconfirmed(await _stored(connector), before)


@pytest.mark.asyncio
async def test_a_registration_whose_collect_fails_after_the_swap_keeps_what_it_confirmed() -> None:
    # The new generation came from a full read: every field in it has the visibility Jira shows now, so the failure
    # after the swap restricts nothing of it.
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    await connector._load_attribute_fields()
    before = {d.key: d.visibility for d in await _stored(connector)}
    await connector._read_attribute_scope_generation()  # the next run starts
    renamed = [{**FIELD_LIST[0], "name": "Story points"}, *FIELD_LIST[1:]]  # a new generation, not an unchanged save
    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(200, renamed))
    real, failed = GenerationalCatalogStore.collect, []

    async def fails_once(store: GenerationalCatalogStore, *args: object, **kwargs: object) -> object:
        if not failed:
            failed.append(True)
            raise ConnectionError("collect down")
        return await real(store, *args, **kwargs)

    with patch.object(GenerationalCatalogStore, "collect", fails_once):
        await connector._load_attribute_fields()
    assert failed and not connector._attribute_fields_read
    assert "Story points" in await _labels(connector)
    assert {d.key: d.visibility for d in await _stored(connector)} == before
    assert any(v is not Visibility.RESTRICTED for v in before.values())
