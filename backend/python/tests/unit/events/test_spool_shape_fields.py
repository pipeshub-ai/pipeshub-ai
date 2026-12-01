"""What START_PARSING carries for the memory reservation of a spooled record (``EventProcessor._spool_shape_fields``)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.file_types import Route
from app.events.events import EventProcessor
from app.events.processor import Processor
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.services.resource_governor import shape_scan
from tests.unit.events.test_events import (
    _drain,
    _make_event_payload,
    _make_event_processor,
)
from tests.unit.events.test_spooled_input_parity import CASES, handle_of
from tests.unit.services.messaging.spool_support import spool  # noqa: F401


@pytest.fixture(autouse=True)
def governor_running():  # noqa: ANN201
    shape_scan.governor_started()
    yield
    shape_scan.governor_stopped()


def _call(route: Route | None, path: str | None, *, secrets: bool = False, service: bool = False):  # noqa: ANN202
    me = SimpleNamespace(_use_service_pipeline=lambda: service)
    dispatch = None if route is None else SimpleNamespace(route=route)
    file = None if path is None else SimpleNamespace(path=path)
    return EventProcessor._spool_shape_fields(me, dispatch, file, scans_for_secrets=secrets)


async def test_a_spooled_csv_carries_its_reader_and_density(tmp_path) -> None:
    path = tmp_path / "f.csv"
    path.write_bytes(b"a,b\n1,2\n3,4\n4,5\n")
    fields = await _call(Route.CSV, str(path))
    assert fields == {"reader": "csv", "spooled": True, "density": 4 / 16, "scan_reason": None}


async def test_a_spooled_text_file_that_cannot_be_read_carries_why(tmp_path) -> None:
    path = tmp_path / "f.csv"
    path.write_bytes(b"\xff\xfe\n")
    fields = await _call(Route.CSV, str(path))
    assert (fields["density"], fields["scan_reason"]) == (None, "encoding")


async def test_a_spooled_binary_file_carries_no_density(tmp_path) -> None:
    path = tmp_path / "f.pdf"
    path.write_bytes(b"%PDF")
    assert await _call(Route.PDF, str(path)) == {"reader": "pdf", "spooled": True}


@pytest.mark.parametrize(
    ("route", "kwargs"),
    [(Route.CSV, {"secrets": True}), (Route.CSV, {"service": True}), (None, {})],
)
async def test_a_record_the_table_does_not_describe_carries_nothing(tmp_path, route, kwargs) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"a\n")
    assert await _call(route, str(path), **kwargs) == {}


async def test_a_record_that_was_not_spooled_carries_nothing() -> None:
    assert await _call(Route.CSV, None) == {}


async def test_no_governor_running_means_no_scan(tmp_path) -> None:
    path = tmp_path / "f.csv"
    path.write_bytes(b"a,b\n1,2\n")
    shape_scan.governor_stopped()  # the fixture's; started again below so its teardown balances
    try:
        assert await _call(Route.CSV, str(path)) == {}
    finally:
        shape_scan.governor_started()


async def _start_parsing(kind: str, data: bytes, *, handle):  # noqa: ANN202
    ext, mime, *_ = CASES[kind]
    ep, _logger, processor, graph = _make_event_processor()
    graph.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}
    event = _make_event_payload(extension=ext, mime_type=mime, buffer=None if handle is not None else data)

    def reader(_name: str):  # noqa: ANN202
        async def read(**_kw):  # noqa: ANN202
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        return MagicMock(side_effect=lambda **kw: read(**kw))

    for name in dir(Processor):
        if name.startswith("process_"):
            setattr(processor, name, reader(name))
    with patch.object(ep, "_find_duplicate_records", AsyncMock(return_value=[])):
        events = await _drain(ep.on_event(event, spool_handle=handle) if handle is not None else ep.on_event(event))
    return next(e for e in events if e.event == IndexingEvent.START_PARSING)


async def test_start_parsing_carries_the_reader_and_the_density_of_a_spooled_csv(spool) -> None:  # noqa: F811  # noqa: F811
    data = CASES["csv"][2]()
    event = await _start_parsing("csv", data, handle=handle_of(spool, data))
    assert (event.data.reader, event.data.spooled, event.data.scan_reason) == ("csv", True, None)
    assert event.data.density == data.count(b"\n") / len(data)


async def test_start_parsing_of_a_record_that_was_not_spooled_carries_no_shape() -> None:
    data = CASES["csv"][2]()
    event = await _start_parsing("csv", data, handle=None)
    assert (event.data.reader, event.data.spooled, event.data.density) == (None, False, None)
