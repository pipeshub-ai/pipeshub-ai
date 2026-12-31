"""CG12: the "Index Generated Code" switch: on for a new connector's form, off when its row is missing, read strictly."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.registry import code_indexing_flags as flags
from app.connectors.core.registry.code_indexing_flags import (
    code_filters_need_full_sync,
    generated_code_on,
    generated_files_enabled,
    generated_files_filter_field,
)
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
)


def _row(on: bool) -> dict:
    return {"generated_files": {"operator": "is", "value": on, "type": "boolean"}}


@pytest.mark.parametrize(("filters", "expected"), [
    (None, False),
    (FilterCollection(), False),
    (FilterCollection.from_dict({"test_files": {"operator": "is", "value": True, "type": "boolean"}}), False),
    (FilterCollection.from_dict(_row(False)), False),
    (FilterCollection.from_dict(_row(True)), True),
])
def test_the_switch_is_off_unless_its_row_says_on(filters: FilterCollection | None, expected: bool) -> None:  # M11
    assert generated_files_enabled(filters) is expected


def test_manual_indexing_does_not_turn_the_switch_off() -> None:
    """Manual indexing reads every indexing switch as off; this one decides which files get a record, so it reads its row."""
    manual = {"enable_manual_sync": {"operator": "is", "value": True, "type": "boolean"}}
    assert generated_files_enabled(FilterCollection.from_dict({**_row(True), **manual}))
    assert not generated_files_enabled(FilterCollection.from_dict({**_row(False), **manual}))
    assert not generated_files_enabled(FilterCollection.from_dict(manual))


def test_a_new_connector_s_form_pre_checks_it() -> None:
    field = generated_files_filter_field()
    assert field.name == "generated_files" and field.default_value is True


def _config(values: dict) -> dict:
    return {"filters": {"indexing": {"values": values}}}


def test_a_toggle_makes_the_next_sync_a_full_one() -> None:
    assert code_filters_need_full_sync(_config(_row(False)), _config(_row(True)))
    assert code_filters_need_full_sync(_config({}), _config(_row(True)))
    assert not code_filters_need_full_sync(_config({}), _config(_row(False)))  # a row at its "off" reading changes nothing


def _service(config: object = None, *, error: Exception | None = None) -> AsyncMock:
    service = AsyncMock()
    service.get_config = AsyncMock(side_effect=error) if error else AsyncMock(return_value=config)
    return service


async def test_the_indexer_reads_the_switch_once_per_connector_for_a_while() -> None:
    service = _service({"filters": {"indexing": {"values": _row(True)}}})
    assert await generated_code_on(service, Connectors.GITHUB.value, "c1")
    assert await generated_code_on(service, Connectors.GITHUB.value, "c1")
    assert service.get_config.await_count == 1


async def test_a_record_created_after_the_last_read_reads_the_switch_again() -> None:
    """A toggle is saved before the sync it starts creates records: an answer read before such a record is read again."""
    service = _service({"filters": {"indexing": {"values": _row(False)}}})
    assert not await generated_code_on(service, Connectors.GITHUB.value, "c4")
    read_at = flags._generated_on["c4"][1]
    service.get_config = AsyncMock(return_value={"filters": {"indexing": {"values": _row(True)}}})
    assert not await generated_code_on(service, Connectors.GITHUB.value, "c4", not_before_ms=read_at)  # older record: cached
    service.get_config.assert_not_awaited()
    assert await generated_code_on(service, Connectors.GITHUB.value, "c4", not_before_ms=read_at + 1)
    service.get_config.assert_awaited_once()


async def test_an_unreadable_config_raises_and_is_never_read_as_off() -> None:
    service = _service(error=RuntimeError("store down"))
    with pytest.raises(FilterSettingsUnavailableError):
        await generated_code_on(service, Connectors.GITLAB.value, "c2")
    assert "c2" not in flags._generated_on


async def test_a_connector_without_the_switch_is_off_with_no_read() -> None:
    service = _service({"filters": {"indexing": {"values": _row(True)}}})
    assert not await generated_code_on(service, "LOCAL REPOSITORY", "c3")
    assert not await generated_code_on(service, Connectors.GITHUB.value, None)
    service.get_config.assert_not_awaited()
