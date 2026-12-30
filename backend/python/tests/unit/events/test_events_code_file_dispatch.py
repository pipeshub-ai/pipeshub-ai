"""Which records ``EventProcessor`` hands to the code-file path, in both parsing modes.

In-process, ``Processor.process_code_document`` decides how a repository file is
read. With ``USE_PARSING_SERVICE=true`` the parsing service picks a parser from
mime and extension alone, so the same decision has to be made before it is called.
"""
from __future__ import annotations

import codecs
import os
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.file_types import Route
from app.events import events
from app.events.events import EventProcessor
from app.modules.parsers.code_parser import engine
from app.modules.parsers.text_decoding import decode_text
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.services.parsing.text_fallback import indexed_as_text_note
from app.utils.user_errors import FILE_TOO_LARGE
from tests.unit.events.test_orchestrator_flow import (
    _make_event_data,
    _make_event_processor,
    _noop_gen,
    _service_clients,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def _repository_event(name: str, mime_type: str, content: bytes) -> dict[str, Any]:
    event = _make_event_data()
    extension = name.rsplit(".", 1)[-1] if "." in name else None
    event["payload"].update(
        recordName=name,
        extension=extension,
        mimeType=mime_type,
        buffer=content,
        filePath=f"src/{name}",
        connectorName="GITLAB",
    )
    return event


def _legacy_processor() -> MagicMock:
    processor = MagicMock()
    processor.indexing_pipeline = AsyncMock()
    processor.project_code_blocks_to_graph = AsyncMock()
    for method in (
        "process_code_document", "process_txt_document", "process_structured_document",
        "process_delimited_document", "process_md_document",
    ):
        setattr(processor, method, MagicMock(side_effect=lambda **_: _noop_gen()))
    return processor


async def _completed() -> AsyncIterator[PipelineEvent]:
    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r"))


def _as_code_file(ep: EventProcessor, mime_type: str) -> None:
    record = ep.graph_provider.get_document.return_value
    record["recordType"] = "CODE_FILE"
    record["mimeType"] = mime_type


async def _drain(ep: EventProcessor, event: dict[str, Any]) -> list[IndexingEvent]:
    return [e.event async for e in ep.on_event(event)]


@pytest.mark.parametrize(
    ("record_type", "mime_type", "extension", "name", "expected"),
    [
        ("FILE", "text/x-python", "py", "main.py", True),
        ("CODE_FILE", "text/plain", "py", "main.py", True),
        ("CODE_FILE", "text/plain", "css", "site.css", True),
        ("CODE_FILE", "text/plain", "csv", "export.csv", True),
        ("CODE_FILE", "application/json", "json", "package-lock.json", True),
        ("CODE_FILE", "application/yaml", "yaml", "pnpm-lock.yaml", True),
        # Formats with a parser of their own keep it.
        ("CODE_FILE", "application/json", "json", "fixtures.json", False),
        ("CODE_FILE", "text/csv", "csv", "export.csv", False),
        ("CODE_FILE", "text/markdown", "md", "README.md", False),
        # Uploads are untouched: only repository files are capped and filtered.
        ("FILE", "text/plain", "txt", "notes.txt", False),
        ("FILE", "application/json", "json", "package-lock.json", False),
    ],
)
def test_which_records_the_code_file_path_decides(
    record_type: str, mime_type: str, extension: str, name: str, expected: bool
) -> None:
    assert EventProcessor._reads_as_code_file(record_type, mime_type, extension, name) is expected


# -- in-process parsing --------------------------------------------------------


async def test_a_plain_text_repository_file_with_no_grammar_is_indexed_as_its_lines() -> None:
    processor = _legacy_processor()
    processor.process_plain_text_document = MagicMock(side_effect=lambda **_: _noop_gen())
    ep = _make_event_processor(processor=processor)
    _as_code_file(ep, "text/plain")

    await _drain(ep, _repository_event("site.css", "text/plain", b"body { margin: 0 }"))

    processor.process_plain_text_document.assert_called_once()
    processor.process_code_document.assert_not_called()
    processor.process_txt_document.assert_not_called()


async def test_a_plain_text_file_of_another_connector_still_goes_to_the_code_file_path() -> None:
    processor = _legacy_processor()
    ep = _make_event_processor(processor=processor)
    _as_code_file(ep, "text/plain")
    event = _repository_event("site.css", "text/plain", b"body { margin: 0 }")
    event["payload"]["connectorName"] = ""

    await _drain(ep, event)

    processor.process_code_document.assert_called_once()
    assert processor.process_code_document.call_args.kwargs["recordName"] == "site.css"


async def test_a_lock_file_goes_to_the_code_file_path_not_the_json_parser() -> None:
    processor = _legacy_processor()
    ep = _make_event_processor(processor=processor)
    _as_code_file(ep, "application/json")

    await _drain(ep, _repository_event("package-lock.json", "application/json", b"{}"))

    # Refused by its name before a twin can be chosen (the refusal moved ahead of the dedup): the status and the reason
    # people see are written there, and the JSON parser never reads it.
    processor._skip_code_file.assert_called_once()
    assert processor._skip_code_file.call_args.args[3] == "generated"
    processor.process_structured_document.assert_not_called()


async def test_an_uploaded_text_file_is_still_read_as_text() -> None:
    processor = _legacy_processor()
    ep = _make_event_processor(processor=processor)
    ep.graph_provider.get_document.return_value["mimeType"] = "text/plain"
    event = _repository_event("notes.txt", "text/plain", b"meeting notes")
    event["payload"]["connectorName"] = ""

    await _drain(ep, event)

    processor.process_txt_document.assert_called_once()
    processor.process_code_document.assert_not_called()


# -- through the parsing service -----------------------------------------------


def _service_processor(processor: MagicMock) -> tuple[EventProcessor, MagicMock]:
    parsing_client, extraction_client, sink_orchestrator = _service_clients()
    ep = _make_event_processor(
        parsing_client=parsing_client,
        extraction_client=extraction_client,
        sink_orchestrator=sink_orchestrator,
        processor=processor,
    )
    return ep, parsing_client


@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_a_generated_file_is_never_sent_to_the_parsing_service() -> None:
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    _as_code_file(ep, "application/json")

    await _drain(ep, _repository_event("package-lock.json", "application/json", b"{}"))

    parsing_client.parse.assert_not_awaited()
    # Refused before the dedup, where the status and the reason people see are written.
    processor._skip_code_file.assert_called_once()
    assert processor._skip_code_file.call_args.args[3] == "generated"


@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_an_oversized_text_file_is_never_sent_to_the_parsing_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024)
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    _as_code_file(ep, "text/plain")

    await _drain(ep, _repository_event("dump.sql", "text/plain", b"INSERT INTO t VALUES (1);\n" * 100))

    parsing_client.parse.assert_not_awaited()
    processor._skip_code_file.assert_called_once()
    assert processor._skip_code_file.call_args.args[3] == "too_large"


@pytest.mark.parametrize(
    ("name", "extension", "mime_type"),
    [
        ("export.csv", "csv", "text/csv"),
        ("export.tsv", "tsv", "text/tab-separated-values"),
    ],
)
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_a_data_file_stored_as_plain_text_is_sent_as_its_own_format(
    name: str, extension: str, mime_type: str
) -> None:
    """The parsing service lets mime win, and text/plain would mean Markdown."""
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    _as_code_file(ep, "text/plain")

    await _drain(ep, _repository_event(name, "text/plain", b"a,b\n1,2\n"))

    sent = parsing_client.parse.await_args.kwargs
    assert (sent["extension"], sent["mime_type"]) == (extension, mime_type)
    processor.process_code_document.assert_not_called()


@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_source_is_sent_with_the_extension_from_its_name_when_the_event_has_none() -> None:
    """With text/plain and no extension the parsing service would read it as Markdown."""
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    _as_code_file(ep, "text/plain")
    event = _repository_event("main.py", "text/plain", b"x = 1\n")
    event["payload"]["extension"] = "unknown"

    await _drain(ep, event)

    assert parsing_client.parse.await_args.kwargs["extension"] == "py"


@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_source_is_sent_with_its_names_extension_when_the_declared_one_disagrees() -> None:
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    _as_code_file(ep, "text/plain")
    event = _repository_event("main.py", "text/plain", b"x = 1\n")
    event["payload"]["extension"] = "json"

    await _drain(ep, event)

    assert parsing_client.parse.await_args.kwargs["extension"] == "py"


@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_an_uploaded_minified_script_is_still_sent_to_the_parsing_service() -> None:
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    ep.graph_provider.get_document.return_value["mimeType"] = "text/javascript"
    event = _repository_event("app.min.js", "text/javascript", b"function a(){return 1}")
    event["payload"]["connectorName"] = ""

    await _drain(ep, event)

    parsing_client.parse.assert_awaited_once()
    processor.process_code_document.assert_not_called()


@pytest.mark.parametrize("name", ["deploy.fish", "Makefile"])
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_a_script_no_grammar_reads_is_not_sent_to_the_parsing_service(name: str) -> None:
    """It would read the script as Markdown, and download the pictures its text mentions."""
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    _as_code_file(ep, "text/plain")
    event = _repository_event(name, "text/plain", b"# ![x](https://pictures.example/a.png)\n")
    event["payload"]["connectorName"] = ""
    ep.graph_provider.get_document.return_value.update(connectorName="", indexingNote=indexed_as_text_note("fish"))
    processor.process_code_document = MagicMock(side_effect=lambda **_: _completed())
    ep.update_record_fields = AsyncMock()

    await _drain(ep, event)

    parsing_client.parse.assert_not_awaited()
    processor.process_code_document.assert_called_once()
    # What an earlier version's reading left on the record goes, as it did when the service read it.
    assert {"indexingNote": None} in [c.args[1] for c in ep.update_record_fields.await_args_list]


@pytest.mark.parametrize("name", ["main.py", "deploy.sh"])
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_source_and_small_text_files_are_sent_unchanged(name: str) -> None:
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    _as_code_file(ep, "text/plain")

    await _drain(ep, _repository_event(name, "text/plain", b"x = 1\n"))

    sent = parsing_client.parse.await_args.kwargs
    assert (sent["extension"], sent["mime_type"]) == (name.rsplit(".", 1)[-1], "text/plain")
    processor.process_code_document.assert_not_called()


# -- secrets (S-2) -------------------------------------------------------------

_LEAKY = b'import os\nPAYMENTS_API_KEY = os.getenv("PAYMENTS_API_KEY", "CANARYSECRET-7f3a9c1e5b2d4086")\n'


def _recorded_redactions(ep: EventProcessor) -> list[int]:
    return [
        call.args[2]["secretsRedacted"]
        for call in ep.graph_provider.update_node.await_args_list
        if "secretsRedacted" in call.args[2]
    ]


async def test_secrets_are_redacted_before_the_code_file_path_sees_the_bytes() -> None:
    processor = _legacy_processor()
    ep = _make_event_processor(processor=processor)
    _as_code_file(ep, "text/plain")

    await _drain(ep, _repository_event("settings.py", "text/plain", _LEAKY))

    sent = processor.process_code_document.call_args.kwargs["code_binary"]
    assert b"CANARYSECRET" not in sent
    assert "«REDACTED:generic-secret»".encode() in sent
    assert _recorded_redactions(ep) == [1]


@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_secrets_are_redacted_before_the_parsing_service_sees_the_bytes() -> None:
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    _as_code_file(ep, "text/plain")

    await _drain(ep, _repository_event("settings.py", "text/plain", _LEAKY))

    sent = parsing_client.parse.await_args.kwargs
    payload = next(v for v in sent.values() if isinstance(v, (bytes, bytearray)))
    assert b"CANARYSECRET" not in payload


async def test_a_clean_file_records_that_it_was_scanned() -> None:
    processor = _legacy_processor()
    ep = _make_event_processor(processor=processor)
    _as_code_file(ep, "text/plain")

    await _drain(ep, _repository_event("main.py", "text/plain", b"x = 1\n"))

    assert processor.process_code_document.call_args.kwargs["code_binary"] == b"x = 1\n"
    # 0, not absent: dedup reuses only twins that carry the mark.
    assert _recorded_redactions(ep) == [0]


_LEAKY_COMPOSE = b'services:\n  db:\n    environment:\n      DB_PASSWORD: "CANARYSECRET-7f3a9c1e5b2d4086"\n'


@pytest.mark.parametrize(("name", "mime_type"), [("README.md", "text/markdown")])
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_a_repository_document_is_scanned_whatever_parser_reads_it(name: str, mime_type: str) -> None:
    """A Markdown file reaches the parsing service, not the code parser, and used to be indexed with its credentials in place."""
    processor = _legacy_processor()
    ep, parsing_client = _service_processor(processor)
    _as_code_file(ep, mime_type)

    await _drain(ep, _repository_event(name, mime_type, _LEAKY_COMPOSE))

    sent = parsing_client.parse.await_args.kwargs
    payload = next(v for v in sent.values() if isinstance(v, (bytes, bytearray)))
    assert b"CANARYSECRET" not in payload
    assert _recorded_redactions(ep) == [1]


@pytest.mark.parametrize(("name", "mime_type"), [
    ("docker-compose.yml", "application/yaml"),
    ("appsettings.json", "application/json"),
])
@pytest.mark.parametrize("service", ["true", "false"])
async def test_a_repository_config_file_is_scanned_before_the_lines_route_indexes_it(
    name: str, mime_type: str, service: str,
) -> None:
    """A repository's YAML and JSON are indexed as their own lines now; the scan still runs ahead of that route in both pipelines."""
    processor = _legacy_processor()
    seen: dict[str, Any] = {}

    async def capture(*_args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        seen["text"] = kwargs.get("text_binary")
        async for event in _noop_gen():
            yield event

    processor.process_plain_text_document = MagicMock(side_effect=capture)
    with patch.dict(os.environ, {"USE_PARSING_SERVICE": service}):
        ep, parsing_client = _service_processor(processor)
        _as_code_file(ep, mime_type)
        ep.graph_provider.get_document.return_value["connectorName"] = "GITLAB"
        ep.config_service = MagicMock(get_config=AsyncMock(return_value={}))  # "Index Generated Code" off: no filters saved
        await _drain(ep, _repository_event(name, mime_type, _LEAKY_COMPOSE))

    text = seen["text"].decode() if isinstance(seen["text"], (bytes, bytearray)) else str(seen["text"])
    assert "CANARYSECRET" not in text
    assert "DB_PASSWORD" in text, "the file's other lines are kept"
    assert parsing_client.parse.await_count == 0, "the lines route never reaches the parsing service"
    assert _recorded_redactions(ep) == [1]


@pytest.mark.parametrize(("record_type", "expected"), [
    ("CODE_FILE", True), ("FILE", False), (None, False),
])
def test_only_repository_files_are_scanned_unless_read_as_code(record_type, expected) -> None:
    assert EventProcessor._scans_for_secrets(record_type, reads_as_code_file=False) is expected
    assert EventProcessor._scans_for_secrets(record_type, reads_as_code_file=True) is True


@pytest.mark.parametrize(("connector", "route", "expected"), [
    ("LOCAL REPOSITORY", Route.TXT, True), ("LOCAL REPOSITORY", Route.YAML, True), ("GITHUB TEAMS", Route.JSON, True),
    # Documents and attachments that are not text are read as they arrived.
    ("LOCAL REPOSITORY", Route.PDF, False), ("GITLAB", Route.DOCX, False), ("GITHUB TEAMS", Route.IMAGE, False),
    ("LOCAL FOLDER", Route.YAML, False), (None, Route.TXT, False),
])
def test_a_file_record_of_a_code_repository_is_scanned_when_it_is_read_as_text(connector, route, expected) -> None:
    assert EventProcessor._scans_for_secrets("FILE", reads_as_code_file=False, connector=connector, route=route) is expected


@pytest.mark.parametrize("codec", ["utf-8", "utf-16-le"])
@pytest.mark.parametrize(("connector", "redacted"), [("LOCAL REPOSITORY", True), ("LOCAL FOLDER", False)])
@pytest.mark.parametrize("service", ["true", "false"])
async def test_a_text_file_record_is_scanned_by_its_connector(connector: str, redacted: bool, service: str, codec: str) -> None:
    """A pushed repository stores values.yaml as a FILE record; it is scanned as the same file from GitHub is."""
    processor = _legacy_processor()
    seen: dict[str, Any] = {}

    async def capture(*_args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        seen["text"] = kwargs.get("text_binary") or kwargs.get("yaml_binary") or kwargs.get("file_content") or kwargs
        async for event in _noop_gen():
            yield event

    for m in ("process_plain_text_document", "process_structured_document", "process_txt_document"):
        setattr(processor, m, MagicMock(side_effect=capture))
    with patch.dict(os.environ, {"USE_PARSING_SERVICE": service}):
        ep, parsing_client = _service_processor(processor)
        record = ep.graph_provider.get_document.return_value
        record.update(recordType="FILE", mimeType="application/yaml", connectorName=connector)
        bom = codecs.BOM_UTF16_LE if codec != "utf-8" else b""
        event = _repository_event("values.yaml", "application/yaml", bom + _LEAKY_COMPOSE.decode().encode(codec))
        event["payload"]["connectorName"] = connector
        await _drain(ep, event)
    sent = [seen.get("text")]
    if parsing_client.parse.await_count:
        sent.append(next(v for v in parsing_client.parse.await_args.kwargs.values() if isinstance(v, (bytes, bytearray))))
    # As a reader reads it: a UTF-16 file is decoded first (its NUL bytes would hide the secret from a byte search).
    blob = "".join(decode_text(s) if isinstance(s, (bytes, bytearray)) else str(s) for s in sent if s is not None).encode()
    assert blob, "the file reached a reader"
    assert (b"CANARYSECRET" not in blob) is redacted
    assert (_recorded_redactions(ep) == [1]) is redacted


@pytest.mark.parametrize("content", [_LEAKY_COMPOSE, codecs.BOM_UTF16_LE + _LEAKY_COMPOSE.decode().encode("utf-16-le")],
                         ids=["utf8", "utf16"])
@pytest.mark.parametrize("service", ["true", "false"])
async def test_a_file_too_large_to_scan_is_not_indexed(monkeypatch: pytest.MonkeyPatch, service: str, content: bytes) -> None:
    """Past the scanner's size cap the file is refused, never indexed as it is and recorded as scanned. It is refused
    as any repository file is: the copy it had indexed before is released with it."""
    monkeypatch.setattr(events, "MAX_SCAN_BYTES", 16)
    processor = _legacy_processor()
    with patch.dict(os.environ, {"USE_PARSING_SERVICE": service}):
        ep, parsing_client = _service_processor(processor)
        ep.graph_provider.get_document.return_value.update(
            recordType="FILE", mimeType="application/yaml", connectorName="LOCAL REPOSITORY",
        )
        event = _repository_event("values.yaml", "application/yaml", content)
        event["payload"]["connectorName"] = "LOCAL REPOSITORY"
        await _drain(ep, event)
    parsing_client.parse.assert_not_awaited()
    processor.process_structured_document.assert_not_called()
    assert _recorded_redactions(ep) == []
    processor._skip_code_file.assert_called_once()
    assert processor._skip_code_file.call_args.args[3:] == ("too_large", FILE_TOO_LARGE)
    assert "virtual_record_id" in processor._skip_code_file.call_args.kwargs


@pytest.mark.parametrize("name", ["app.cfg", "setup.cfg", "deploy.log"])
@pytest.mark.parametrize("connector", ["LOCAL REPOSITORY", "GITHUB TEAMS", "GITLAB"])
def test_a_cfg_or_log_file_of_a_repository_is_scanned(name: str, connector: str) -> None:
    """Every text route of a repository file is scanned, the one read as capped lines included."""
    from app.connectors.sources.local_folder.connector import _mime

    ext = name.rsplit(".", 1)[1]
    dispatch, _, reads_as_code = EventProcessor._read_plan("FILE", _mime(name, ext), ext, name, name, None)
    assert dispatch is not None and dispatch.route is Route.PLAIN_TEXT  # read as lines: it reaches read_code
    assert EventProcessor._scans_for_secrets("FILE", reads_as_code_file=reads_as_code, connector=connector,
                                             route=dispatch.route)


@pytest.mark.parametrize(("content", "refused"), [
    (b"x" * 64, True), (b"\xd0\xcf\x11\xe0\x00\x00" + b"x" * 64, False), (codecs.BOM_UTF16_LE + "x".encode("utf-16-le") * 64, True),
], ids=["text", "binary", "utf16-text"])
async def test_a_binary_file_past_the_scan_cap_is_left_as_it_is_not_refused(
    monkeypatch: pytest.MonkeyPatch, content: bytes, refused: bool,
) -> None:
    """Binary content is not scanned at any size, so the size cap refuses only text."""
    monkeypatch.setattr(events, "MAX_SCAN_BYTES", 16)
    ep = MagicMock(update_record_fields=AsyncMock())
    out = await EventProcessor._redact_code_secrets(ep, {"_key": "rec-1"}, "mail.msg", content)
    assert (out is None) is refused
    if not refused:
        assert out == content


@pytest.mark.parametrize("name", ["fixtures.json", "values.yml", "site.css"])
@pytest.mark.parametrize("service", ["true", "false"])
async def test_a_repository_json_yaml_or_text_file_stored_as_plain_text_never_reaches_the_parsing_service(name: str, service: str) -> None:
    """Indexed as its own lines, as its parser label says, in both pipelines."""
    processor = _legacy_processor()
    seen: dict[str, Any] = {}

    async def capture(*_a: Any, **kw: Any) -> Any:  # noqa: ANN401
        seen["text"] = kw.get("text_binary")
        async for event in _noop_gen():
            yield event

    processor.process_plain_text_document = MagicMock(side_effect=capture)
    with patch.dict(os.environ, {"USE_PARSING_SERVICE": service}):
        ep, parsing_client = _service_processor(processor)
        _as_code_file(ep, "text/plain")
        await _drain(ep, _repository_event(name, "text/plain", b"b: 1\n# kept\na: 2\n"))

    assert parsing_client.parse.await_count == 0
    processor.process_code_document.assert_not_called()
    assert seen["text"] == "b: 1\n# kept\na: 2\n"
