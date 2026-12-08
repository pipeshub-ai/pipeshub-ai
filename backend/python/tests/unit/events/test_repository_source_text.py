"""A repository's file is source: whichever reader its type names, its lines are indexed as they are."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.events.events import DedupDecision
from tests.unit.events.test_events import (
    _drain,
    _make_event_payload,
    _make_event_processor,
    _mock_processor_gen,
)

_PROCESSORS = ("process_txt_document", "process_structured_document", "process_html_document",
               "process_md_document", "process_plain_text_document", "process_code_document")


async def _routed(ext: str, mime: str, connector: str, content: bytes) -> list[str]:
    ep, _, processor, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": "FILE", "connectorName": connector}
    for method in _PROCESSORS:
        setattr(processor, method, MagicMock(side_effect=_mock_processor_gen))
    processor._mark_record = AsyncMock()
    with patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                      return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)):
        await _drain(ep.on_event(_make_event_payload(
            extension=ext, mime_type=mime, buffer=content, record_name=f"sample.{ext}", connector_name=connector,
        )))
    return [name for name, *_ in processor.method_calls if name.startswith("process_")]


@pytest.mark.parametrize("connector", ["LOCAL REPOSITORY", "GITHUB", "GITHUB TEAMS", "GITLAB", "GITLAB PERSONAL"])
@pytest.mark.parametrize(
    ("ext", "mime", "content"),
    [
        ("idl", "text/plain", b"// c\n interface A {\n * x\n};\n"),
        ("gn", "text/plain", b"import(\"//a.gni\")\n"),
        ("json", "application/json", b'{"a": [1, 2]}\n'),
        ("html", "text/html", b"<div id=a></div>\n<script>x()</script>\n"),
        ("yaml", "application/yaml", b"a:\n  - b\n"),
    ],
)
async def test_a_repository_file_is_indexed_as_its_own_lines(connector: str, ext: str, mime: str, content: bytes) -> None:
    assert await _routed(ext, mime, connector, content) == ["process_plain_text_document"]


@pytest.mark.parametrize(
    ("ext", "mime", "connector", "reader"),
    [
        ("json", "application/json", "DRIVE", "process_structured_document"),
        ("html", "text/html", "DRIVE", "process_html_document"),
        ("txt", "text/plain", "DRIVE", "process_txt_document"),
        ("md", "text/markdown", "LOCAL REPOSITORY", "process_md_document"),
    ],
)
async def test_a_document_or_a_markdown_file_keeps_its_reader(ext: str, mime: str, connector: str, reader: str) -> None:
    assert await _routed(ext, mime, connector, b"x\n") == [reader]




async def test_a_repository_json_file_reaches_the_lines_route_as_the_bytes_it_was_served_as() -> None:
    """The indexer fetches a `.json` served as application/json: with the raw flag the buffer is the file, so the lines survive."""
    from aiohttp import web

    from app.utils.api_call import make_api_call

    body = '{\n  "zeta": 1,\n  "alpha": [\n    1,\n    2\n  ]\n}\n'

    async def handler(_request: web.Request) -> web.Response:
        return web.Response(body=body.encode(), content_type="application/json")

    app = web.Application()
    app.router.add_get("/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        response = await make_api_call(f"http://127.0.0.1:{port}/stream", "t", spool_body=True, raw_body=True)
    finally:
        await runner.cleanup()

    ep, _, processor, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": "FILE", "connectorName": "GITHUB"}
    seen: dict[str, object] = {}

    async def capture(*_a: object, **kw: object):  # noqa: ANN202
        seen["text"] = kw.get("text_binary")
        async for event in _mock_processor_gen():
            yield event

    for method in _PROCESSORS:
        setattr(processor, method, MagicMock(side_effect=_mock_processor_gen))
    processor.process_plain_text_document = MagicMock(side_effect=capture)
    processor._mark_record = AsyncMock()
    with patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                      return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)):
        await _drain(ep.on_event(_make_event_payload(
            extension="json", mime_type="application/json", buffer=response["data"], record_name="a.json", connector_name="GITHUB",
        )))
    text = seen["text"].decode() if isinstance(seen["text"], (bytes, bytearray)) else seen["text"]
    assert text.split("\n") == body.split("\n")


async def test_the_record_handler_asks_for_the_raw_body_only_of_a_repository_connector() -> None:
    from app.modules.parsers.text.source_text import is_repository_connector

    assert is_repository_connector("GITHUB") and is_repository_connector("local repository")
    assert not is_repository_connector("DRIVE") and not is_repository_connector(None) and not is_repository_connector("")


@pytest.mark.parametrize(("mime", "first", "second"), [
    ("text/html", b"<html><body><p>PASS</p><script>assert_equals(f(1), 10);</script></body></html>\n",
     b"<html><body><p>PASS</p><script>assert_equals(g(2), 20);</script></body></html>\n"),
    ("text/html", b"<div id=a>x</div>\n", b"<div id=b>x</div>\n"),
    ("application/json", b'{"a": 1, "b": 2}\n', b'{"b": 2, "a": 1}\n'),
])
def test_two_repository_files_that_differ_in_any_byte_never_share_a_hash(mime: str, first: bytes, second: bytes) -> None:
    ep, *_ = _make_event_processor()
    assert len(first) == len(second) and first != second
    for connector in ("LOCAL REPOSITORY", "GITHUB", "GITHUB TEAMS", "GITLAB", "GITLAB PERSONAL"):
        assert ep._hash_for_dedup(first, "FILE", mime, connector) != ep._hash_for_dedup(second, "FILE", mime, connector)
        assert ep._hash_for_dedup(first, "CODE_FILE", mime, connector) == ep._hash_for_dedup(first, "CODE_FILE", mime, connector)
    # A document connector keeps the normalised comparison (a renamed id or key order is still the same document).
    assert ep._hash_for_dedup(first, "FILE", mime, "DRIVE") == ep._hash_for_dedup(second, "FILE", mime, "DRIVE")


async def test_the_dedup_check_hashes_a_repository_files_bytes() -> None:
    import hashlib

    ep, _, _, gp = _make_event_processor()
    gp.update_node = AsyncMock(return_value=True)
    ep._find_duplicate_records = AsyncMock(return_value=[])
    ep.update_record_fields = AsyncMock(return_value=True)
    ep._require_persisted = MagicMock()
    html = b"<html><body><script>a()</script><p>x</p></body></html>\n"
    doc = {"_key": "rec-1", "orgId": "org-1", "recordType": "FILE", "mimeType": "text/html", "connectorName": "GITHUB",
           "sizeInBytes": len(html)}
    decision = await ep._check_duplicate_by_md5(html, doc)
    assert decision.skip_indexing is False
    fields = ep.update_record_fields.await_args_list[0].args[1]
    assert fields["md5Checksum"] == hashlib.md5(html).hexdigest()


def test_the_repository_names_are_known_without_loading_the_connectors(monkeypatch: pytest.MonkeyPatch) -> None:
    """The indexing and query services ask per record; loading every connector to answer costs them ~200 MB."""
    import sys

    from app.modules.parsers.text import source_text

    monkeypatch.setitem(sys.modules, "app.connectors.core.factory.connector_factory", None)  # any import of it fails
    getattr(source_text.repository_connector_names, "cache_clear", lambda: None)()
    assert source_text.is_repository_connector("GITHUB") and not source_text.is_repository_connector("DRIVE")


def test_the_repository_connectors_are_the_ones_flagged_in_their_metadata() -> None:
    from app.connectors.core.factory.connector_factory import ConnectorFactory
    from app.modules.parsers.text.source_text import repository_connector_names

    flagged = {
        str(cls._connector_metadata["name"]).upper()
        for cls in ConnectorFactory.list_connectors().values()
        if getattr(cls, "_connector_metadata", {}).get("isCodeRepository") is True
    }
    assert flagged == repository_connector_names() == {
        "LOCAL REPOSITORY", "GITHUB", "GITHUB TEAMS", "GITLAB", "GITLAB PERSONAL",
    }
    # Every registered connector states the flag (no connector reads as one by its filters or category).
    assert all("isCodeRepository" in cls._connector_metadata for cls in ConnectorFactory.list_connectors().values()
               if hasattr(cls, "_connector_metadata"))


@pytest.mark.parametrize("connector", ["GITHUB", "GITLAB"])
@pytest.mark.parametrize(("ext", "mime", "content", "reader"), [
    ("pdf", "application/pdf", b"%PDF-1.4\n", "_dispatch_pdf_binary"),
    ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"PK\x03\x04", "process_docx_document"),
    ("png", "image/png", b"\x89PNG\r\n", "process_image"),
    ("txt", "text/plain", b"a note\n", "process_plain_text_document"),
])
async def test_an_attachment_keeps_its_reader_unless_it_is_text(connector: str, ext: str, mime: str, content: bytes, reader: str) -> None:
    """The lines route covers the files the text, JSON, YAML and HTML readers read; a PDF, Office or image attachment keeps its own."""
    ep, _, processor, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": "FILE", "connectorName": connector}
    seen: list[str] = []

    def stub(name: str):  # noqa: ANN202
        def call(*_a: object, **_k: object):  # noqa: ANN202
            seen.append(name)
            return _mock_processor_gen()
        return call

    for method in [*_PROCESSORS, "process_docx_document", "process_image"]:
        setattr(processor, method, MagicMock(side_effect=stub(method)))
    processor._mark_record = AsyncMock()
    with patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                      return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)), \
         patch.object(ep, "_dispatch_pdf_binary", side_effect=stub("_dispatch_pdf_binary")):
        await _drain(ep.on_event(_make_event_payload(
            extension=ext, mime_type=mime, buffer=content, record_name=f"att.{ext}", connector_name=connector,
        )))
    assert seen == [reader]


@pytest.mark.parametrize("connector", ["LOCAL REPOSITORY", "GITHUB", "GITLAB"])
@pytest.mark.parametrize("mime", ["text/plain", "text/markdown"])
async def test_a_dot_markdown_file_is_read_as_markdown_not_as_lines(connector: str, mime: str) -> None:
    assert "process_plain_text_document" not in await _routed("markdown", mime, connector, b"# Title\n")


@pytest.mark.parametrize("connector", ["LOCAL REPOSITORY", "GITHUB", "GITLAB"])
@pytest.mark.parametrize(("ext", "mime"), [("json", "application/json"), ("yaml", "application/yaml"), ("html", "text/html"),
                                           ("txt", "text/plain")])
@pytest.mark.parametrize(("content", "why"), [(b'{"a": 1}\n' * 400, "too_large"), (b"\x00\x01\x02" * 100, "binary")])
async def test_a_repository_file_the_lines_route_would_take_is_skipped_when_too_large_or_binary(
    monkeypatch: pytest.MonkeyPatch, connector: str, ext: str, mime: str, content: bytes, why: str,
) -> None:
    from app.modules.parsers.code_parser import engine

    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024)
    ep, _, processor, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": "FILE", "connectorName": connector}
    skipped: list[tuple[str, str]] = []

    async def skip(_name: str, _rid: str, _size: int, cause: str, reason: str | None, **_kw: object):  # noqa: ANN202
        skipped.append((cause, reason or ""))
        async for event in _mock_processor_gen():
            yield event

    for method in _PROCESSORS:
        setattr(processor, method, MagicMock(side_effect=_mock_processor_gen))
    processor._skip_code_file = MagicMock(side_effect=skip)
    processor._mark_record = AsyncMock()
    with patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                      return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)):
        await _drain(ep.on_event(_make_event_payload(
            extension=ext, mime_type=mime, buffer=content, record_name=f"a.{ext}", connector_name=connector,
        )))
    assert [cause for cause, _ in skipped] == ["too_large" if why == "too_large" else "binary"]
    processor.process_plain_text_document.assert_not_called()


@pytest.mark.parametrize("content", ['{"a": 1}\n' * 400, "\x00\x01\x02" * 100], ids=["too_large", "binary"])
async def test_a_repository_file_that_arrives_as_text_is_held_to_the_same_limits(monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    from app.modules.parsers.code_parser import engine

    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024)
    ep, _, processor, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": "FILE", "connectorName": "GITHUB"}
    skipped: list[str] = []

    async def skip(_n: str, _r: str, _s: int, cause: str, _reason: str | None, **_kw: object):  # noqa: ANN202
        skipped.append(cause)
        async for event in _mock_processor_gen():
            yield event

    for method in _PROCESSORS:
        setattr(processor, method, MagicMock(side_effect=_mock_processor_gen))
    processor._skip_code_file = MagicMock(side_effect=skip)
    processor._mark_record = AsyncMock()
    with patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                      return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)):
        await _drain(ep.on_event(_make_event_payload(
            extension="json", mime_type="application/json", buffer=content, record_name="a.json", connector_name="GITHUB",
        )))
    assert len(skipped) == 1
    processor.process_plain_text_document.assert_not_called()


async def _routed_as(
    record_type: str, ext: str, mime: str, connector: str, content: bytes, *, service: str = "false", name: str | None = None,
) -> list[str]:
    processor = await _processed_as(record_type, ext, mime, connector, content, service=service, name=name)
    return [call for call, *_ in processor.method_calls if call.startswith("process_")]


async def _processed_as(
    record_type: str, ext: str, mime: str, connector: str, content: bytes, *, service: str = "false", name: str | None = None,
) -> MagicMock:
    """The processor (its readers mocked) after one record event."""
    import os

    ep, _, processor, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": record_type, "connectorName": connector, "mimeType": mime}
    for method in _PROCESSORS:
        setattr(processor, method, MagicMock(side_effect=_mock_processor_gen))
    processor._mark_record = AsyncMock()
    with patch.dict(os.environ, {"USE_PARSING_SERVICE": service}), \
         patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                      return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)):
        await _drain(ep.on_event(_make_event_payload(
            extension=ext, mime_type=mime, buffer=content, record_name=name or f"a.{ext}", connector_name=connector,
        )))
    return processor


@pytest.mark.parametrize("service", ["false", "true"])
@pytest.mark.parametrize(("connector", "record_type"), [
    ("GITHUB", "CODE_FILE"), ("GITHUB TEAMS", "CODE_FILE"), ("GITLAB", "CODE_FILE"), ("GITLAB PERSONAL", "CODE_FILE"),
    ("LOCAL REPOSITORY", "FILE"),
])
@pytest.mark.parametrize(("ext", "content"), [
    ("json", b'{\n  "b": 1,\n  "a": 2\n}\n'), ("yaml", b"b: 1\n# kept\na: 2\n"), ("yml", b"b: 1\n"), ("txt", b"a note\n * star\n"),
])
async def test_a_repository_data_or_text_file_takes_the_lines_route_whatever_its_stored_mime_and_record_type(
    connector: str, record_type: str, ext: str, content: bytes, service: str,
) -> None:
    """GitHub and GitLab store their files as CODE_FILE with text/plain; the label says source_text, so the reader must be it."""
    from app.modules.pipeline import parser_identity as pi

    for mime in ("text/plain",):
        assert await _routed_as(record_type, ext, mime, connector, content, service=service) == ["process_plain_text_document"], mime
        label = "source_text@1" if ext == "txt" else "source_text_packed@1"  # JSON and YAML are packed by line
        assert pi.parser_key(mime, ext, f"a.{ext}", record_type, service=service == "true", connector_name=connector) == label


@pytest.mark.parametrize("service", ["false", "true"])
@pytest.mark.parametrize(("connector", "record_type"), [("GITHUB", "CODE_FILE"), ("GITLAB", "CODE_FILE"), ("LOCAL REPOSITORY", "FILE")])
@pytest.mark.parametrize(("ext", "mime", "content", "packed"), [
    ("json", "application/json", b'{\n  "b": 1\n}\n', True), ("yaml", "text/plain", b"b: 1\n", True),
    ("yml", "text/plain", b"b: 1\n", True), ("css", "text/plain", b"a {\n  color: red;\n}\n", True),  # repositories store CSS as text/plain
    ("html", "text/html", b"<div></div>\n", False), ("txt", "text/plain", b"a note\n", False),
    ("log", "text/plain", b"line 1\n", False),
])
async def test_a_repository_data_file_read_as_lines_is_marked_as_source_lines_and_markup_is_not(
    connector: str, record_type: str, ext: str, mime: str, content: bytes, packed: bool, service: str,
) -> None:
    """JSON, YAML and CSS are packed by line in the vector store; HTML and text keep a point per line for exact lookups."""
    processor = await _processed_as(record_type, ext, mime, connector, content, service=service)
    processor.process_plain_text_document.assert_called_once()
    assert processor.process_plain_text_document.call_args.kwargs.get("source_lines") is packed


@pytest.mark.parametrize(("ext", "mime"), [("log", "text/plain"), ("json", "application/json"), ("txt", "text/plain")])
async def test_another_connectors_text_file_is_not_marked_as_source_lines(ext: str, mime: str) -> None:
    processor = await _processed_as("FILE", ext, mime, "DRIVE", b"line 1\nline 2\n")
    calls = [call for call in processor.method_calls if call[0].startswith("process_")]
    assert len(calls) == 1
    assert not calls[0].kwargs.get("source_lines")


@pytest.mark.parametrize("connector", ["GITHUB", "GITLAB"])
@pytest.mark.parametrize(("name", "content"), [
    ("package-lock.json", b'{"lockfileVersion": 3}\n'), ("app.min.js", b"function a(){return 1}"), ("events.ndjson", b'{"a": 1}\n'),
])
async def test_a_generated_repository_file_is_still_skipped_not_indexed_as_lines(connector: str, name: str, content: bytes) -> None:
    ext = name.rsplit(".", 1)[-1]
    routed = await _routed_as("CODE_FILE", ext, "text/plain", connector, content, name=name)
    assert "process_plain_text_document" not in routed


@pytest.mark.parametrize(("connector", "record_type", "ext", "mime"), [
    ("LOCAL REPOSITORY", "FILE", "json", "application/json"), ("GITHUB", "CODE_FILE", "yaml", "text/plain"),
    ("GITLAB", "CODE_FILE", "txt", "text/plain"),
])
async def test_a_repository_lines_file_is_indexed_while_the_parsing_circuit_is_open(
    monkeypatch: pytest.MonkeyPatch, connector: str, record_type: str, ext: str, mime: str,
) -> None:
    """The lines route never calls the parsing service, so its outage must not fail the record; a document still fails fast."""
    import os

    from app.services.base_client import ServiceUnavailableError

    for name, expect_fail in ((f"a.{ext}", False), ("a.md", True)):
        ep, _, processor, gp = _make_event_processor()
        ep.parsing_client = MagicMock(circuit_open=True)
        ep.extraction_client = MagicMock()
        ep.sink_orchestrator = MagicMock()
        gp.get_document.return_value = {"_key": "rec-1", "recordType": record_type, "connectorName": connector, "mimeType": mime}
        for method in _PROCESSORS:
            setattr(processor, method, MagicMock(side_effect=_mock_processor_gen))
        processor.process_plain_text_document = MagicMock(side_effect=_mock_processor_gen)
        processor._mark_record = AsyncMock()
        md = name.endswith(".md")
        with patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"}), \
             patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                          return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)):
            events = ep.on_event(_make_event_payload(
                extension="md" if md else ext, mime_type="text/markdown" if md else mime, buffer=b"# a\n" if md else b"a: 1\n",
                record_name=name, connector_name=connector,
            ))
            if expect_fail:
                with pytest.raises(ServiceUnavailableError):
                    await _drain(events)
            else:
                await _drain(events)
                processor.process_plain_text_document.assert_called_once()


@pytest.mark.parametrize("connector", ["GITHUB", "GITLAB"])
async def test_a_repository_line_span_source_is_read_by_the_code_reader_not_the_lines_reader(connector: str) -> None:
    """An .idl has a line-span language, so it is code with no symbols (as the registry says), not a data or text file."""
    routed = await _routed_as("CODE_FILE", "idl", "text/plain", connector, b"interface A {\n * x\n};\n")
    assert routed == ["process_code_document"]
    from app.modules.pipeline import parser_identity as pi

    for service in (False, True):  # the label is not the lines reader's: the code reader builds this record
        assert pi.parser_key("text/plain", "idl", "a.idl", "CODE_FILE", service=service, connector_name=connector) is None


@pytest.mark.parametrize("mime", [None, "text/plain", "text/markdown", "application/json", "application/yaml", "image/png"])
def test_a_markdown_extension_is_labelled_as_md_is_whatever_its_stored_mime(mime: str | None) -> None:
    """`.markdown` is `.md`'s other name: the parsing service and the identity key read it exactly as they read `.md`."""
    from app.config import file_types
    from app.modules.pipeline import parser_identity as pi

    assert file_types.parse_format(mime, "markdown") == file_types.parse_format(mime, "md")
    for service in (False, True):
        assert pi.parser_key(mime, "markdown", "a.markdown", "FILE", service=service) == \
            pi.parser_key(mime, "md", "a.md", "FILE", service=service)

def _build_log(lines: int = 12_000) -> bytes:
    return b"".join(f"line {n:05d} of the build output, padded to make the file longer than the log cap\n".encode() for n in range(1, lines + 1))


async def _indexed_text(
    record_type: str, ext: str, mime: str, connector: str, content: bytes, *, name: str | None = None,
) -> tuple[list[str], list[str]]:
    ep, _, processor, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": record_type, "connectorName": connector, "mimeType": mime}
    seen: list[str] = []
    skipped: list[str] = []

    async def capture(*_a: object, **kw: object):  # noqa: ANN202
        text = kw.get("text_binary") or kw.get("txt_binary")
        seen.append(text.decode() if isinstance(text, (bytes, bytearray)) else str(text))
        async for event in _mock_processor_gen():
            yield event

    async def skip(_n: str, _r: str, _s: int, cause: str, _reason: str | None, **_kw: object):  # noqa: ANN202
        skipped.append(cause)
        async for event in _mock_processor_gen():
            yield event

    for method in _PROCESSORS:
        setattr(processor, method, MagicMock(side_effect=_mock_processor_gen))
    processor.process_plain_text_document = MagicMock(side_effect=capture)
    processor.process_txt_document = MagicMock(side_effect=capture)
    processor._skip_code_file = MagicMock(side_effect=skip)
    processor._mark_record = AsyncMock()
    with patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                      return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)):
        await _drain(ep.on_event(_make_event_payload(
            extension=ext, mime_type=mime, buffer=content, record_name=name or f"build.{ext}", connector_name=connector,
        )))
    return seen, skipped


@pytest.mark.parametrize("ext", ["log", "cfg"])
@pytest.mark.parametrize(("connector", "record_type"), [
    ("LOCAL REPOSITORY", "FILE"), ("GITHUB", "CODE_FILE"), ("GITLAB", "CODE_FILE"),
])
async def test_a_repository_log_over_the_log_cap_is_kept_whole_as_its_own_lines(connector: str, record_type: str, ext: str) -> None:
    """The head-and-tail cut of a .log or .cfg would give the file's tail under the wrong line numbers."""
    content = _build_log()
    assert len(content) > 256 * 1024
    seen, skipped = await _indexed_text(record_type, ext, "text/plain", connector, content)
    assert skipped == [] and len(seen) == 1
    assert seen[0] == content.decode(), "every line, in order, with no omission marker"
    assert "omitted" not in seen[0]


@pytest.mark.parametrize(("connector", "record_type"), [("LOCAL REPOSITORY", "FILE"), ("GITHUB", "CODE_FILE")])
async def test_a_repository_log_over_the_code_size_limit_is_skipped_not_cut(
    monkeypatch: pytest.MonkeyPatch, connector: str, record_type: str,
) -> None:
    from app.modules.parsers.code_parser import engine

    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 300 * 1024)
    seen, skipped = await _indexed_text(record_type, "log", "text/plain", connector, _build_log())
    assert seen == [] and skipped == ["too_large"]


async def test_another_connectors_log_over_the_cap_is_still_cut_to_its_head_and_tail() -> None:
    seen, skipped = await _indexed_text("FILE", "log", "text/plain", "DRIVE", _build_log())
    assert skipped == [] and len(seen) == 1
    assert "omitted" in seen[0] and len(seen[0]) < len(_build_log().decode())


@pytest.mark.parametrize(("connector", "record_type"), [
    ("LOCAL REPOSITORY", "FILE"), ("GITHUB", "CODE_FILE"), ("GITHUB TEAMS", "CODE_FILE"), ("GITLAB", "CODE_FILE"),
    ("GITLAB PERSONAL", "CODE_FILE"),
])
@pytest.mark.parametrize(("name", "mime"), [
    ("package-lock.json", "application/json"), ("package-lock.json", "text/plain"), ("yarn.lock", "text/plain"),
    ("Cargo.lock", "text/plain"), ("events.jsonl", "text/plain"), ("events.ndjson", "application/json"),
    ("events.ndjson", "text/plain"), ("app.min.js", "text/plain"),
])
async def test_a_repository_file_skipped_by_name_never_reaches_the_lines_reader(
    connector: str, record_type: str, name: str, mime: str,
) -> None:
    """Lock files, minified bundles and line-delimited data are skipped on every connector, whatever route and mime they arrive by."""
    ext = name.rsplit(".", 1)[-1]
    seen, skipped = await _indexed_text(record_type, ext, mime, connector, b'{"a": 1}\n' * 10, name=name)
    assert seen == [], "no lines were indexed"
    if record_type == "FILE" and ext != "js":  # a code file, or a file with a grammar, takes the code path, which skips it itself
        assert len(skipped) == 1, "the file is skipped with its reason"


def test_name_skip_reads_the_path_when_the_name_alone_is_clean() -> None:
    from app.modules.parsers.code_parser.routing import name_skip

    assert name_skip("lock.json") is None
    assert name_skip("lock.json", "frontend/package-lock.json").skip_cause.value == "generated"
    assert name_skip("data.txt", "logs/data.ndjson") is None, "only a lock or generated path counts, not a path's data extension"


@pytest.mark.parametrize("connector", ["LOCAL REPOSITORY", "GITHUB"])
@pytest.mark.parametrize(("ext", "mime", "content", "cause"), [
    ("json", "application/json", b"version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 10\n", "lfs_pointer"),
    ("yaml", "application/yaml", b"# Code generated by protoc-gen-go. DO NOT EDIT.\nsyntax: x\n", "generated"),
    ("txt", "text/plain", b"version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 10\n", "lfs_pointer"),
])
async def test_the_lines_route_skips_lfs_pointers_and_generated_content_as_the_code_route_does(
    connector: str, ext: str, mime: str, content: bytes, cause: str,
) -> None:
    record_type = "FILE" if connector == "LOCAL REPOSITORY" else "CODE_FILE"
    seen, skipped = await _indexed_text(record_type, ext, mime, connector, content, name=f"data.{ext}")
    if record_type == "FILE":
        assert seen == [] and skipped == [cause]
    else:  # a code file: its code path skips it itself, so nothing is indexed as lines either way
        assert seen == []


@pytest.mark.parametrize("service", ["false", "true"])
@pytest.mark.parametrize("name", ["BUILD.gn", "a.gni", "a.mojom", "a.test-mojom", "a.idl", "a.webidl", "a.pdl", "a.grdp", "a.m", "a.mm"])
async def test_a_local_repository_line_span_language_file_is_still_read_as_lines(name: str, service: str) -> None:
    """A pushed repository keeps these as FILE records: their language has no grammar, and the lines route reads them verbatim
    (the txt reader would turn a `*` comment line into a list item)."""
    ext = name.rsplit(".", 1)[-1]
    routed = await _routed_as("FILE", ext, "text/plain", "LOCAL REPOSITORY", b"interface A {\n * x\n};\n", service=service, name=name)
    assert routed == ["process_plain_text_document"], routed


@pytest.mark.parametrize("connector", ["GITHUB", "GITHUB TEAMS", "GITLAB", "GITLAB PERSONAL"])
@pytest.mark.parametrize("name", ["BUILD.gn", "a.mojom", "a.idl", "a.mm"])
async def test_a_git_host_line_span_language_file_stays_with_the_code_reader(connector: str, name: str) -> None:
    ext = name.rsplit(".", 1)[-1]
    routed = await _routed_as("CODE_FILE", ext, "text/plain", connector, b"interface A {\n};\n", name=name)
    assert routed == ["process_code_document"], routed
