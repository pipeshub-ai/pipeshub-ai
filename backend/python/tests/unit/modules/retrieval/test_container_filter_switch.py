"""``SEARCH_CONTAINER_FILTER``: search takes the record-scoped path unless the deployment sets it to ``on``.

The container filter ranks candidates from whole connectors and collections, readable or not, and the access
check drops the unreadable ones afterwards; so the scores and order of what a user may open can depend on
records they cannot. The record-scoped path ranks only what the user may open. Anything but an explicit
``on`` (unset, a typo, a failed read) keeps the record-scoped path.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
from app.utils.logger import log_record_fields
from tests.support.fresh_module import fresh_copy
from tests.support.log_capture import assert_not_logged


@pytest.mark.parametrize("raw", ["on", "ON", " on ", "On\n", "\ton\t"])
def test_on_turns_the_container_filter_on(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("SEARCH_CONTAINER_FILTER", raw)
    assert mod._container_filter_enabled() is True


def test_unset_keeps_the_record_scoped_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SEARCH_CONTAINER_FILTER", raising=False)
    assert mod._container_filter_enabled() is False


@pytest.mark.parametrize("raw", ["", "off", "true", "1", "yes", "enabled", "onn", "o n", "on,off", '"on"', "on # comment", "\uff2f\uff2e"])
def test_any_other_value_keeps_the_record_scoped_path(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("SEARCH_CONTAINER_FILTER", raw)
    assert mod._container_filter_enabled() is False


def test_a_test_starts_on_the_record_scoped_route_whatever_the_shell_exported() -> None:
    # The module read SEARCH_CONTAINER_FILTER when pytest imported it; the root conftest pins the shipped default.
    assert mod.SEARCH_CONTAINER_FILTER is False


@pytest.mark.usefixtures("container_filter_on")
def test_the_container_fixture_turns_the_route_on_after_the_pin() -> None:
    assert mod.SEARCH_CONTAINER_FILTER is True


def test_a_failed_read_keeps_the_record_scoped_path() -> None:
    with patch.object(mod.os, "getenv", side_effect=RuntimeError("environment unreadable")):
        assert mod._container_filter_enabled() is False


def test_the_shipped_default_is_the_record_scoped_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a process started without the variable holds: the module run again into a private copy, as an import would."""
    monkeypatch.delenv("SEARCH_CONTAINER_FILTER", raising=False)
    assert fresh_copy(mod).SEARCH_CONTAINER_FILTER is False


def _service(graph: MagicMock) -> mod.RetrievalService:
    service = mod.RetrievalService.__new__(mod.RetrievalService)
    service.graph_provider = graph
    service.logger = MagicMock()
    service._excluded_demo_apps = AsyncMock(return_value=[])
    service._get_user_cached = AsyncMock(return_value={"_key": "user-key"})
    service._get_accessible_virtual_ids_task = AsyncMock(return_value={"v1": "r1"})
    return service


def _graph_that_serves_containers() -> MagicMock:
    graph = MagicMock()
    graph.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app-1"}), scope_connector_ids=None)
    )
    return graph


@pytest.mark.asyncio
async def test_switch_off_never_asks_for_containers_even_when_the_store_serves_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mod, "SEARCH_CONTAINER_FILTER", False)
    graph = _graph_that_serves_containers()
    service = _service(graph)

    containers, accessible, user = await service._resolve_search_scope("u1", "o1", {}, None)

    assert containers is None
    assert accessible == {"v1": "r1"}
    assert user == {"_key": "user-key"}
    graph.get_accessible_containers.assert_not_awaited()
    service._get_accessible_virtual_ids_task.assert_awaited()


@pytest.mark.asyncio
async def test_switch_on_takes_the_container_path_when_the_store_serves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mod, "SEARCH_CONTAINER_FILTER", True)
    graph = _graph_that_serves_containers()
    service = _service(graph)

    containers, _accessible, _user = await service._resolve_search_scope("u1", "o1", {}, None)

    assert containers is not None
    assert containers.app_ids == frozenset({"app-1"})
    graph.get_accessible_containers.assert_awaited_once()
    service._get_accessible_virtual_ids_task.assert_not_awaited()


def _scope_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("search.scope_path")]


def _service_from_mocks(mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store) -> mod.RetrievalService:
    registry = MagicMock()
    registry.strategy_name = "single"
    return mod.RetrievalService(
        logger=logging.getLogger("test.scope_path"),
        config_service=mock_config_service,
        collection_registry=registry,
        vector_db_service=mock_vector_db_service,
        graph_provider=mock_graph_provider,
        blob_store=mock_blob_store,
    )


@pytest.mark.parametrize(("on", "path"), [(False, "record_scoped"), (True, "container")])
def test_start_up_names_the_path_in_force_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, on: bool, path: str,
    mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store,
) -> None:
    monkeypatch.setattr(mod, "SEARCH_CONTAINER_FILTER", on)
    monkeypatch.setattr(mod, "_SEARCH_CONTAINER_FILTER_IGNORED", False)
    caplog.set_level(logging.INFO, logger="test.scope_path")

    for _ in range(2):
        _service_from_mocks(mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store)

    lines = _scope_lines(caplog)
    assert [(r.getMessage(), r.levelno, log_record_fields(r).get("path")) for r in lines] == [
        ("search.scope_path", logging.INFO, path)
    ]


def test_a_value_other_than_on_is_named_ignored_without_the_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store,
) -> None:
    monkeypatch.setenv("SEARCH_CONTAINER_FILTER", "Enabled-Sentinel-7")
    monkeypatch.setattr(mod, "SEARCH_CONTAINER_FILTER", mod._container_filter_enabled())
    monkeypatch.setattr(mod, "_SEARCH_CONTAINER_FILTER_IGNORED", mod._container_filter_ignored())
    caplog.set_level(logging.INFO, logger="test.scope_path")

    _service_from_mocks(mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store)

    lines = _scope_lines(caplog)
    assert [(r.getMessage(), r.levelno, log_record_fields(r).get("path")) for r in lines] == [
        ("search.scope_path", logging.INFO, "record_scoped"),
        ("search.scope_path.value_ignored", logging.WARNING, "record_scoped"),
    ]
    assert_not_logged(caplog.records, "Enabled-Sentinel-7")


@pytest.mark.parametrize(("raw", "ignored"), [(None, False), ("", False), ("  ", False), ("on", False), (" On ", False), ("true", True), ("1", True)])
def test_only_a_set_value_other_than_on_counts_as_ignored(monkeypatch: pytest.MonkeyPatch, raw: str | None, ignored: bool) -> None:
    if raw is None:
        monkeypatch.delenv("SEARCH_CONTAINER_FILTER", raising=False)
    else:
        monkeypatch.setenv("SEARCH_CONTAINER_FILTER", raw)
    assert mod._container_filter_ignored() is ignored


def test_a_failed_read_is_not_reported_as_ignored() -> None:
    with patch.object(mod.os, "getenv", side_effect=RuntimeError("environment unreadable")):
        assert mod._container_filter_ignored() is False
