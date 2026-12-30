"""A pushed item of every type a request may name keeps its text: read back typed, it can be opened, and
indexing takes it from what the store holds."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, get_args
from unittest.mock import MagicMock

import pytest

from app.connectors.sources.custom_source import contract, graph_writes, stream
from app.connectors.sources.custom_source.model import Change, Content
from app.events.events import EventProcessor
from tests.integration.graph_db.test_custom_source_writer import (
    STORED,
    access,
    answers,
    body,
    box,
    s,  # noqa: F401  (the fixture, on the three stores)
)
from tests.unit.services.messaging.test_record_handler import (
    TestAPushedReleaseWithContent as _PushedRelease,  # another name, or its cases are collected here again
)

if TYPE_CHECKING:
    from tests.integration.graph_db.test_custom_source_writer import Source

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _named_types() -> set[str]:
    """The type names the public contract lets a request name."""
    for model in vars(contract).values():
        field = getattr(model, "model_fields", {}).get("type")
        if field is not None:
            names = {value for part in get_args(field.annotation) for value in get_args(part)}
            if "ticket" in names:
                return names
    raise AssertionError("no model in contract.py names the item types")


class _Read:
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def chunks(self) -> Any:  # noqa: ANN401
        yield self.data

    async def close(self) -> None:
        return


def _storage(source: Source) -> type:
    """The storage service over the bytes the test's upload double kept."""

    class Storage:
        def __init__(self, *_: object) -> None:
            pass

        async def info(self, org_id: str, document_id: str) -> Any:  # noqa: ANN401
            assert org_id == source.org
            return MagicMock(is_deleted=False) if document_id in source.content.stored else None

        async def open_bound(self, org_id: str, document_id: str, *_: object, **__: object) -> _Read:
            return _Read(source.content.stored[document_id].data.encode())

    return Storage


async def test_the_text_of_every_type_is_read_back_and_opened(
    s: Source, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    assert _named_types() == set(graph_writes._CLASSES)
    names = [None, *sorted(_named_types())]
    changes = [
        Change(
            "item", f"t-{name}", version=1, content=Content(title=f"t-{name}", body=body(f"text of {name}"), type=name),
            container="box", access=access(1, "none", "ann"),
        )
        for name in names
    ]
    assert answers(await s.writer.apply(s.ctx, [box("box", "ann"), *changes])) == [STORED] * (len(names) + 1)
    monkeypatch.setattr(stream, "StorageDocuments", _storage(s))
    # The upload double names its documents with UUIDs, not with the ids the storage service gives out.
    monkeypatch.setattr(stream, "is_storage_document_id", bool)

    lost: dict[str, str] = {}
    for name in names:
        external_id = f"t-{name}"
        kept = await s.record(external_id)
        record = await s.provider.get_record_by_id(s.id("item", external_id))
        cls = graph_writes._CLASSES[name or "file"][0]
        read = (record.storage_document_id, record.size_in_bytes, record.md5_hash, record.push_origin)
        wrote = (kept["storageDocumentId"], kept["sizeInBytes"], kept.get("md5Checksum"), True)
        if type(record) is not cls or read != wrote:
            lost[external_id] = f"{type(record).__name__} {read}"
            continue
        response = await stream.stream_stored_content(record, config_service=MagicMock(), logger=logging.getLogger(__name__))
        assert b"".join([chunk async for chunk in response.body_iterator]) == f"text of {name}".encode()
    assert lost == {}


# A code file's title need not name a file: none of these may decide whether its text is read.
_CODE_TITLES = ("Retry helper", "helper.zzz", "main.py", "notes.backup zuvaki")


async def test_indexing_takes_every_type_that_came_with_text(s: Source) -> None:  # noqa: F811
    with_text = {f"t-{name}": (name, f"t-{name}") for name in _named_types()}
    with_text |= {f"code-{n}": ("code_file", title) for n, title in enumerate(_CODE_TITLES)}
    changes = [
        Change(
            "item", external_id, version=1, content=Content(title=title, body=body("some text"), type=name),
            container="box", access=access(1, "none", "ann"),
        )
        for external_id, (name, title) in with_text.items()
    ]
    # The source refuses a new item without content, so there is none without text to hand to indexing here; the
    # handler's own tests cover a release or iteration that was saved without content.
    assert answers(await s.writer.apply(s.ctx, [box("box", "ann"), *changes])) == [STORED] * (len(changes) + 1)

    deliver = _PushedRelease()._deliver
    taken = {}
    for external_id in with_text:
        pipeline, _ = await deliver(await s.record(external_id))
        taken[external_id] = pipeline.called

    assert taken == dict.fromkeys(with_text, True)


async def test_the_message_the_source_publishes_is_read_as_text(s: Source) -> None:  # noqa: F811
    changes = {"release": ("release", "v1.2"), "iteration": ("iteration", "Sprint 4")}
    changes |= {f"code-{n}": ("code_file", title) for n, title in enumerate(_CODE_TITLES)}
    s.sent()
    await s.writer.apply(s.ctx, [box("box", "ann"), *(
        Change(
            "item", external_id, version=1, content=Content(title=title, body=body("some text"), type=name),
            container="box", access=access(1, "none", "ann"),
        )
        for external_id, (name, title) in changes.items()
    )])
    messages = {m["recordId"]: m for event, m in s.sent() if event == "newRecord"}

    deliver = _PushedRelease()._deliver
    for external_id, (name, title) in changes.items():
        pipeline, _ = await deliver(await s.record(external_id), messages[s.id("item", external_id)])

        assert pipeline.called, external_id
        event = pipeline.call_args.args[0]
        read = event["payload"]
        record_type = graph_writes._CLASSES[name][1].value
        dispatch, _, _ = EventProcessor._read_plan(
            record_type, read["mimeType"], read.get("extension"), read.get("filePath"), title, event["gateRoute"],
        )
        assert dispatch is not None, external_id
