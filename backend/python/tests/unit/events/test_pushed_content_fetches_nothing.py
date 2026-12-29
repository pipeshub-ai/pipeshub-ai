"""Pushed HTML and Markdown make indexing open no connection, through either parser backend.

The guard is the name lookup every outbound request needs, so a fetch by any client is seen.
"""

import json
import os
import socket
from collections.abc import AsyncIterator, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.events.processor import Processor
from app.modules.parsers.blocks.blocks_parser import BlocksParser
from app.modules.parsers.html_parser.docling_html_parser import DoclingHtmlParser
from app.modules.parsers.html_parser.selectolax_html_parser import SelectolaxHtmlParser
from app.modules.parsers.image_parser.image_parser import ImageParser
from app.modules.parsers.markdown.docling_markdown_parser import DoclingMarkdownParser
from app.modules.parsers.markdown.markdown_it_parser import MarkdownItParser
from app.modules.parsers.markdown.mdx_parser import MDXParser
from app.modules.parsers.push_origin import record_is_push_origin

HOSTILE_HTML = b"""<html><body><h1>Report</h1>
<img src="http://attacker.example/a.png" alt="a">
<img srcset="http://attacker.example/b.png 1x" alt="b">
<picture><source srcset="http://attacker.example/c.webp"><img src="//attacker.example/d.png" alt="d"></picture>
<svg><image href="http://attacker.example/e.svg"/></svg>
<link rel="stylesheet" href="http://attacker.example/f.css">
<iframe src="http://attacker.example/g"></iframe>
<p style="background:url(http://attacker.example/h.png)">text <img src="http://attacker.example/i.png"></p>
<table><tr><td><img src="http://attacker.example/j.png" alt="j"></td></tr></table>
</body></html>"""

HOSTILE_MD = b"""# Report
![a](http://attacker.example/a.png)
![b][ref]
<img src="http://attacker.example/c.png">

| h |
|---|
| ![d](http://attacker.example/d.png) |

[ref]: http://attacker.example/b.png
"""

BLOCKS = {"blocks": [], "block_groups": [{
    "index": 0, "type": "text_section", "requires_processing": True, "format": "markdown",
    "data": HOSTILE_MD.decode(),
}]}


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    def refuse(host: object, *_args: object, **_kwargs: object) -> None:
        asked.append(str(host))
        raise socket.gaierror("no network in this test")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    return asked


def _parsers() -> dict:
    markdown, docling_markdown = MarkdownItParser(), DoclingMarkdownParser(MagicMock(), MagicMock())
    return {
        "md": markdown,
        "md-docling": docling_markdown,
        "html": SelectolaxHtmlParser(),
        "html-docling": DoclingHtmlParser(MagicMock(), MagicMock()),
        "mdx": MDXParser(markdown),
        "mdx-docling": MDXParser(docling_markdown),
        "blocks": BlocksParser(MagicMock(), MagicMock()),
    }


@pytest.fixture
def no_docling() -> Iterator[None]:
    with patch("app.modules.parsers.pdf.docling_processor.DoclingProcessor") as docling, \
         patch("app.modules.parsers.blocks.blocks_parser.enhance_tables_with_llm", AsyncMock()):
        docling.return_value.parse_document = AsyncMock(return_value=MagicMock(model_dump_json=MagicMock(return_value="{}")))
        docling.return_value.create_blocks = AsyncMock()
        yield


def _content(name: str) -> bytes:
    if name == "blocks":
        import json
        return json.dumps(BLOCKS).encode()
    return HOSTILE_HTML if name.startswith("html") else HOSTILE_MD


@pytest.mark.parametrize("name", list(_parsers()))
async def test_a_parser_told_not_to_fetch_opens_no_connection(name, lookups, no_docling) -> None:
    await _parsers()[name].parse(_content(name), "page", {"allow_remote_fetch": False})
    assert lookups == []


@pytest.mark.parametrize("name", list(_parsers()))
async def test_the_guard_sees_the_fetch_that_is_allowed(name, lookups, no_docling) -> None:
    await _parsers()[name].parse(_content(name), "page")
    assert lookups, "the parser no longer fetches, so the test above proves nothing"


def test_every_record_of_a_custom_source_is_pushed_content() -> None:
    assert record_is_push_origin({"connectorName": "CUSTOM SOURCE"})
    assert record_is_push_origin(MagicMock(push_origin=False, external_revision_id=None, connector_name=Connectors.CUSTOM_SOURCE))
    assert not record_is_push_origin({"connectorName": "KB"})


def _processor(record: dict) -> Processor:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value=record)
    config = MagicMock()
    config.get_config = AsyncMock(return_value={})
    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        return Processor(
            logger=MagicMock(), config_service=config, indexing_pipeline=MagicMock(), graph_provider=graph,
            parsers={"md": MarkdownItParser(), "html": SelectolaxHtmlParser(), "mdx": MDXParser(MarkdownItParser()),
                     "png": ImageParser(MagicMock())},
            document_extractor=MagicMock(), sink_orchestrator=MagicMock(),
        )


def _record(connector: str) -> dict:
    return {
        "_key": "r1", "orgId": "o1", "recordName": "page", "recordType": "FILE", "externalRecordId": "e",
        "connectorId": "c1", "connectorName": connector, "origin": "CONNECTOR", "version": 0,
        "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }


def _run(processor: Processor, kind: str) -> AsyncIterator:
    common = {"recordName": "page", "recordId": "r1", "virtual_record_id": "v1"}
    html = {**common, "version": 0, "source": "s", "orgId": "o1"}
    if kind == "html":
        return processor.process_html_document(**html, html_binary=HOSTILE_HTML)
    if kind == "epub":
        return processor.process_epub_document(**html, epub_binary=b"")
    if kind == "md":
        return processor.process_md_document(**common, md_binary=HOSTILE_MD)
    if kind == "mdx":
        return processor.process_mdx_document(**html, mdx_content=HOSTILE_MD)
    return processor.process_txt_document(
        **html, txt_binary=HOSTILE_MD, recordType="FILE", connectorName="s", origin="CONNECTOR")


async def _drain_to_parsed(events: AsyncIterator) -> None:
    async for event in events:
        if event.event == "parsing_complete":
            break
    await events.aclose()


@pytest.mark.parametrize("backend", ["default", "docling"])
@pytest.mark.parametrize("kind", ["html", "epub", "md", "mdx", "txt"])
async def test_the_in_process_path_fetches_nothing_for_a_custom_source(kind, backend, lookups, no_docling) -> None:
    book = MagicMock()
    book.to_html.return_value = HOSTILE_HTML
    processor = _processor(_record("CUSTOM SOURCE"))
    if backend == "docling":
        processor.parsers.update(md=DoclingMarkdownParser(MagicMock(), MagicMock()),
                                 html=DoclingHtmlParser(MagicMock(), MagicMock()))
    with patch("app.events.processor.read_epub", return_value=book), \
         patch.dict(os.environ, {"USE_PARSING_SERVICE": "false"}):
        await _drain_to_parsed(_run(processor, kind))
    assert lookups == []


@pytest.mark.parametrize("kind", ["html", "epub", "md", "mdx", "txt"])
async def test_the_in_process_path_still_fetches_for_other_connectors(kind, lookups) -> None:
    book = MagicMock()
    book.to_html.return_value = HOSTILE_HTML
    with patch("app.events.processor.read_epub", return_value=book):
        await _drain_to_parsed(_run(_processor(_record("DRIVE")), kind))
    assert lookups


@pytest.mark.parametrize(("connector", "sent"), [("CUSTOM SOURCE", "false"), ("DRIVE", None)])
async def test_the_parsing_service_is_told_not_to_fetch(connector, sent) -> None:
    """``USE_PARSING_SERVICE=true``: the flag and the lightweight parser go with the file, to the form sent."""
    from app.events.events import EventProcessor
    from app.services.parsing.client import ParsingClient

    client = ParsingClient.__new__(ParsingClient)
    posted: dict = {}

    async def post(*_args: object, **kwargs: object) -> None:
        posted.update(kwargs["data"])
        raise LookupError("sent")

    client._config_service, client._post_with_grant = None, post
    client._timeout = MagicMock(read=1.0)
    events = EventProcessor.__new__(EventProcessor)
    events.logger, events.parsing_client = MagicMock(), client
    events.extraction_client, events.sink_orchestrator = MagicMock(), MagicMock()
    run = events._orchestrate_via_services(
        record_id="r1", org_id="o1", virtual_record_id="v1", record_name="page.md", mime_type="text/markdown",
        extension="md", event_type="newRecord", prev_virtual_record_id=None, file_content=HOSTILE_MD,
        allow_remote_fetch=not record_is_push_origin({"connectorName": connector}),
    )
    with patch.dict(os.environ, {"PARSER_BACKEND": "docling"}), \
         patch("app.events.events.indexing_allows", AsyncMock(return_value=True)), pytest.raises(LookupError):
        await anext(run)
    assert posted.get("allow_remote_fetch") == sent
    assert posted["provider"] == ("default" if sent else "docling")


@pytest.mark.parametrize("allow", [False, True])
async def test_the_parse_route_hands_the_flag_to_the_parser(allow, monkeypatch) -> None:
    """A field the route does not declare is dropped without a word, and the parser would fetch."""
    from app.services.parsing.interface import ParserProvider
    from tests.unit.api.routes.test_parsing_routes import _ok_result
    from tests.unit.api.routes.test_parsing_routes_stage_budget import _client_for

    seen: dict = {}

    async def parse(_content: bytes, _name: str, config: dict) -> object:
        seen.update(config)
        return _ok_result()

    await _client_for(parse, monkeypatch).parse(
        file_content=b"# a", record_name="a.md", mime_type="text/markdown", extension="md",
        provider=ParserProvider.DEFAULT, allow_remote_fetch=allow,
    )
    assert seen.get("allow_remote_fetch") is (None if allow else False)


@pytest.mark.parametrize("kind", ["html", "md"])
async def test_a_record_deleted_under_the_parse_fetches_nothing(kind, lookups) -> None:
    processor = _processor(None)
    await _drain_to_parsed(_run(processor, kind))
    assert lookups == []


async def test_a_parser_told_not_to_fetch_refuses_blocks_with_a_remote_image() -> None:
    from app.modules.parsers.push_origin import PushImageNotInlinedError

    blocks = {"blocks": [{"index": 0, "type": "image", "format": "txt", "data": {"uri": "https://attacker.example/a.png"}}],
              "block_groups": []}
    config = MagicMock()
    config.get_config = AsyncMock(return_value={})
    parser = BlocksParser(logger=MagicMock(), config_service=config)
    with pytest.raises(PushImageNotInlinedError):
        await parser.parse(json.dumps(blocks).encode(), "x.json", config={"allow_remote_fetch": False})
