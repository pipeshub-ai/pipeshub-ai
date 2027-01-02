"""A sync that cannot read its connector's saved settings stops.

The default ``ConfigurationService.get_config`` answers a store that is down like a key that is not set. Read as "no
filters", that syncs, and indexes, everything the filters leave out, until the next full sync.
"""

from __future__ import annotations

import importlib
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.registry.filters import (
    FilterSettingsUnavailableError,
    load_connector_filters,
)

if TYPE_CHECKING:
    from collections.abc import Callable

PATH = "/services/connectors/conn-1/config"
KEPT_OUT = {"created": {"operator": "is_after", "type": "datetime", "value": {"start": 1_700_000_000_000, "end": None}}}
NEVER_SAVED = {"auth": {"authType": "API_TOKEN"}}
SAVED = {**NEVER_SAVED, "filters": {"sync": {"values": KEPT_OUT}, "indexing": {"values": {}}}}


class Store:
    """The settings store as ``ConfigurationService`` reads it: a failure is raised only for a caller that asks."""

    def __init__(self, config: dict[str, Any] | None) -> None:
        self.config, self.down = config, False

    async def get_config(self, key: str, default: object = None, *, raise_on_error: bool = False, **_: object) -> object:
        assert key == PATH, key
        if not self.down:
            return self.config
        if raise_on_error:
            raise ConnectionError("the store did not answer")
        return default


class Started(BaseException):
    """The sync got past its settings. Not an ``Exception``: a phase that catches its own failures must not catch this."""


def _linear(connector: Any, start: Callable[..., None]) -> None:  # noqa: ANN401
    connector._fetch_users = start


def _jira(connector: Any, start: Callable[..., None]) -> None:  # noqa: ANN401
    connector._stop_if_signed_out = AsyncMock()
    connector.data_entities_processor.get_all_active_users = start


def _gitlab(connector: Any, start: Callable[..., None]) -> None:  # noqa: ANN401
    # Before all else it puts right what an older version stored, and no filter has a say in that. So does Salesforce.
    connector.bring_item_keys_in_line = AsyncMock()
    connector.repos = MagicMock(cancel_timestamp_backfill=AsyncMock(), forget_targets=start)
    connector.runtime = MagicMock(refresh_token_if_needed=AsyncMock())


def _salesforce(connector: Any, start: Callable[..., None]) -> None:  # noqa: ANN401
    connector._file_with_their_records = AsyncMock()
    connector._reinitialize_token_if_needed = AsyncMock()
    connector._get_api_version = start


def _drupal_wiki(connector: Any, start: Callable[..., None]) -> None:  # noqa: ANN401
    connector._sync_users = start


#: Module, class, and what makes the first step after the settings are read say so.
CONNECTORS = {
    "linear": ("linear.connector", "LinearConnector", _linear),
    "jira": ("atlassian.jira_cloud.connector", "JiraConnector", _jira),
    "gitlab": ("gitlab.connector", "GitLabConnector", _gitlab),
    "salesforce": ("salesforce.connector", "SalesforceConnector", _salesforce),
    "drupal_wiki": ("drupal_wiki.connector", "DrupalWikiConnector", _drupal_wiki),
}


@pytest.fixture(params=CONNECTORS)
def sync(request: pytest.FixtureRequest) -> Any:  # noqa: ANN401
    """A connector of each kind over ``Store``, whose source and graph are not there: ``Started`` ends a run that gets past
    its settings."""
    module, name, prepare = CONNECTORS[request.param]
    cls = getattr(importlib.import_module(f"app.connectors.sources.{module}"), name)
    store = Store(SAVED)
    connector = cls(logging.getLogger("unread-settings"), AsyncMock(), MagicMock(), store, "conn-1", "team", "admin-1")
    connector.data_source = MagicMock()
    connector.data_entities_processor.org_id = "org-1"  # a mock's str() would count as a call in _writes
    connector.drop_authenticator_link_if_listed = AsyncMock()
    connector.notify = connector.notify_and_wait = AsyncMock()

    def start(*_: object, **__: object) -> None:
        raise Started

    prepare(connector, start)
    connector.store = store
    return connector


def _writes(connector: Any) -> list[str]:  # noqa: ANN401
    """What the run asked of the graph, except the reads, whether it may sync access (a connector without a licence does
    not, as this one), and the gate it takes away before every run."""
    return [name for name, _, _ in connector.data_entities_processor.mock_calls
            if name != "withdraw_team_app_edge" and not name.startswith("skips_permission_writes")]


async def test_a_run_whose_settings_cannot_be_read_stops_and_says_so(sync: Any) -> None:  # noqa: ANN401
    sync.store.down = True

    with pytest.raises(FilterSettingsUnavailableError, match="saved settings could not be read"):
        await sync.run_sync()

    assert _writes(sync) == [] and sync.data_store_provider.mock_calls == []
    (notice,) = sync.notify.await_args_list
    assert "saved settings could not be read" in notice.kwargs["message"]

    sync.store.down = False
    with pytest.raises(Started):
        await sync.run_sync()
    assert sync.sync_filters.get("created") is not None


async def test_a_connector_without_any_saved_settings_stops_too(sync: Any) -> None:  # noqa: ANN401
    """A connector that exists has its sign-in there: nothing at all is a wrong answer, not "no filters"."""
    sync.store.config = None
    with pytest.raises(FilterSettingsUnavailableError, match="saved settings are missing"):
        await sync.run_sync()
    assert _writes(sync) == []


@pytest.mark.parametrize("config", [{}, NEVER_SAVED, {**NEVER_SAVED, "filters": {}}, {**NEVER_SAVED, "filters": None}])
async def test_a_connector_whose_filters_were_never_saved_syncs_as_before(sync: Any, config: dict[str, Any]) -> None:  # noqa: ANN401
    sync.store.config = config
    with pytest.raises(Started):
        await sync.run_sync()
    assert not sync.sync_filters and not sync.indexing_filters


async def test_saved_filters_apply_and_a_row_nobody_can_read_is_skipped_as_before(sync: Any) -> None:  # noqa: ANN401
    values = {**KEPT_OUT, "nonsense": {"operator": "is"}, "nothing": None}
    sync.store.config = {**NEVER_SAVED, "filters": {"sync": {"values": values}}}
    with pytest.raises(Started):
        await sync.run_sync()
    assert sync.sync_filters.get("created").get_value()[0] == 1_700_000_000_000
    assert sync.sync_filters.get("nonsense") is None


# ---------------------------------------------------------------------- the loader

@pytest.mark.parametrize("required", [False, True])
async def test_a_store_that_is_down_never_reads_as_no_filters(required: bool) -> None:
    store = Store(SAVED)
    store.down = True
    with pytest.raises(FilterSettingsUnavailableError):
        await load_connector_filters(store, "any", "conn-1", required=required)


async def test_required_reads_the_filters_of_a_connector_marked_disabled() -> None:
    """Being switched off while a run starts does not lift its filters."""
    store = Store({**SAVED, "enabled": False})
    assert (await load_connector_filters(store, "any", "conn-1", required=True))[0].get("created") is not None
    assert not (await load_connector_filters(store, "any", "conn-1"))[0]
