"""How ``Processor.process_code_document`` reads a file from a code repository.

A file with no source grammar used to be parsed whole as Markdown, whatever it
was and however large. These tests pin what happens instead: data files go to
the parser for their format, generated files are skipped, the text fallback is
capped, and the event loop keeps turning while a large file is parsed.
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import ExtensionTypes, ProgressStatus
from app.events import processor as processor_module
from app.events.processor import Processor
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.modules.parsers.code_parser import engine
from app.modules.parsers.code_parser.code_file_parser import CodeFileParser
from app.modules.parsers.code_parser.routing import repository_text_skip
from app.modules.parsers.csv.csv_parser import CSVParser
from app.modules.parsers.excel.prompt_template import CSVHeaderDetection
from app.services.messaging.config import IndexingEvent
from app.services.parsing.interface import ParseResult

if TYPE_CHECKING:
    from app.modules.transformers.transformer import TransformContext

RECORD = {
    "_key": "rec-1",
    "orgId": "org-1",
    "recordName": "file",
    "recordType": "CODE_FILE",
    "indexingStatus": "IN_PROGRESS",
    "version": 1,
    "origin": "CONNECTOR",
    "connectorName": "GITLAB",
    "connectorId": "conn-1",
    "externalRecordId": "ext-1",
    "mimeType": "text/plain",
}
DONE = [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]


def _one_block() -> BlocksContainer:
    return BlocksContainer(
        blocks=[Block(index=0, type=BlockType.TEXT, data="hello", format=DataFormat.TXT)]
    )


class _Pipeline:
    """Stands in for the indexing pipeline: these tests stop at the parser."""

    applied: list[TransformContext] = []

    def __init__(self, **_: object) -> None:
        pass

    async def apply(self, ctx: TransformContext) -> None:
        _Pipeline.applied.append(ctx)


class Harness:
    def __init__(self) -> None:
        self.md = MagicMock(name="markdown parser")
        self.md.extract_and_replace_images = MagicMock(side_effect=lambda text: (text, []))
        self.md.parse_to_blocks = AsyncMock(return_value=_one_block())

        self.csv = MagicMock(name="csv parser")
        self.csv.read_raw_rows = MagicMock(return_value=[["a", "b"], ["1", "2"]])
        self.csv.find_tables_in_csv = MagicMock(
            return_value=[{"raw_rows": [["a", "b"], ["1", "2"]], "start_row": 1, "end_row": 2}]
        )
        self.csv.get_blocks_from_csv_with_multiple_tables = AsyncMock(return_value=_one_block())
        self.tsv = MagicMock(name="tsv parser")
        self.tsv.read_raw_rows = MagicMock(return_value=[["a", "b"], ["1", "2"]])
        self.tsv.find_tables_in_csv = MagicMock(return_value=[])
        self.tsv.get_blocks_from_csv_with_multiple_tables = AsyncMock(return_value=_one_block())

        self.json = MagicMock(name="json parser")
        self.json.parse = AsyncMock(return_value=ParseResult(block_container=_one_block()))
        self.yaml = MagicMock(name="yaml parser")
        self.yaml.parse = AsyncMock(return_value=ParseResult(block_container=_one_block()))

        self.code = MagicMock(name="code parser")
        self.code.parse_to_blocks = MagicMock(return_value=_one_block())
        self.code.parse_to_blocks_off_loop = AsyncMock(return_value=_one_block())

        self.graph = AsyncMock()
        self.graph.get_document.return_value = dict(RECORD)
        self.graph.update_node.return_value = True
        self.logger = MagicMock()
        self.pipeline = MagicMock()
        self.pipeline.release_abandoned_virtual_record = AsyncMock()
        self.sink = MagicMock()

        parsers = {
            ExtensionTypes.MD.value: self.md,
            ExtensionTypes.CSV.value: self.csv,
            ExtensionTypes.TSV.value: self.tsv,
            ExtensionTypes.JSON.value: self.json,
            ExtensionTypes.YAML.value: self.yaml,
            ExtensionTypes.CODE.value: self.code,
        }
        with patch.object(processor_module, "DoclingClient"), \
             patch.object(processor_module, "DoclingProcessor"):
            self.processor = Processor(
                logger=self.logger,
                # A saved config with no filters: "Index Generated Code" off (the indexer reads the switch first).
                config_service=MagicMock(get_config=AsyncMock(return_value={})),
                indexing_pipeline=self.pipeline,
                graph_provider=self.graph,
                parsers=parsers,
                document_extractor=MagicMock(),
                sink_orchestrator=self.sink,
            )
        self.processor._get_llm_for_role = AsyncMock(return_value=(MagicMock(), None))

    async def run(self, name: str, content: bytes, extension: str | None = None) -> list:
        if extension is None and "." in name:
            extension = name.rsplit(".", 1)[-1].lower()
        with patch.object(processor_module, "IndexingPipeline", _Pipeline):
            return [
                event.event
                async for event in self.processor.process_code_document(
                    recordName=name,
                    recordId="rec-1",
                    code_binary=content,
                    virtual_record_id="vr-1",
                    extension=extension,
                    file_path=f"repo/{name}",
                )
            ]

    def status_writes(self) -> list[dict]:
        return [
            call.args[2] for call in self.graph.update_node.call_args_list
            if "indexingStatus" in call.args[2]
        ]

    def parsed_as_markdown(self) -> bool:
        return self.md.parse_to_blocks.await_count > 0

    def parsed_as_code(self) -> bool:
        return (
            self.code.parse_to_blocks.call_count + self.code.parse_to_blocks_off_loop.await_count
        ) > 0

    def log_lines(self) -> str:
        return "\n".join(str(call.args[0]) for call in self.logger.debug.call_args_list)


@pytest.fixture
def harness() -> Harness:
    _Pipeline.applied = []
    return Harness()


# -- data files go to the parser for their format ----------------------------


async def test_a_csv_in_a_repository_is_read_by_the_csv_parser(harness: Harness) -> None:
    events = await harness.run("customers.csv", b"a,b\n1,2\n")

    assert events == DONE
    harness.csv.read_raw_rows.assert_called_once()
    harness.csv.get_blocks_from_csv_with_multiple_tables.assert_awaited_once()
    assert not harness.parsed_as_markdown()
    assert not harness.parsed_as_code()


async def test_a_tsv_in_a_repository_is_read_by_the_tsv_parser(harness: Harness) -> None:
    await harness.run("customers.tsv", b"a\tb\n1\t2\n")

    harness.tsv.read_raw_rows.assert_called_once()
    harness.csv.read_raw_rows.assert_not_called()
    assert not harness.parsed_as_markdown()


async def test_a_json_file_in_a_repository_is_indexed_as_its_own_lines(harness: Harness) -> None:
    events = await harness.run("fixtures.json", b'{\n  "zeta": 1,\n  "name": "x"\n}\n')

    assert events == DONE
    harness.json.parse.assert_not_awaited()
    assert not harness.parsed_as_markdown()
    assert [b.data for b in _Pipeline.applied[0].record.block_containers.blocks] == ['{\n  "zeta": 1,\n  "name": "x"\n}']
    # Marked as code text, the vector store packs its lines; as prose each line was a point of its own.
    assert [b.format for b in _Pipeline.applied[0].record.block_containers.blocks] == [DataFormat.CODE]


async def test_a_large_repository_data_file_parsed_in_a_worker_is_still_marked_code(
    harness: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple] = []

    async def submit(fn, *args, **_kw):  # noqa: ANN202
        seen.append(args)
        return fn(*args)

    monkeypatch.setattr(processor_module.parse_pool, "should_offload", lambda _size: True)
    monkeypatch.setattr(processor_module.parse_pool, "submit", submit)
    await harness.run("fixtures.json", b'{\n  "name": "x"\n}\n')

    assert [args[1:] for args in seen] == [(DataFormat.CODE,)]
    assert [b.format for b in _Pipeline.applied[0].record.block_containers.blocks] == [DataFormat.CODE]


async def test_a_plain_text_document_not_from_a_repository_stays_prose(harness: Harness) -> None:
    """A log, a configuration file or a rejected file read as text keeps its sentence points: only source lines are packed."""
    with patch.object(processor_module, "IndexingPipeline", _Pipeline):
        events = [e.event async for e in harness.processor.process_plain_text_document("a.log", "rec-1", "one\ntwo\n", "vr-1")]
    assert events == DONE
    assert [b.format for b in _Pipeline.applied[0].record.block_containers.blocks] == [DataFormat.TXT]


async def test_a_file_its_reader_rejected_is_read_as_prose_not_as_source_lines(harness: Harness) -> None:
    """The text fallback of a rejected document (JSON, HTML, MSG) is not a repository's lines."""
    async def plain(*_a: object, **_kw: object):  # noqa: ANN202
        for event in DONE:
            yield MagicMock(event=event)

    harness.processor.process_plain_text_document = MagicMock(side_effect=plain)
    async for _ in harness.processor._read_as_text(
        "a.json", "rec-1", "{ not json", "vr-1", "json", None, None, ValueError("bad json"),
    ):
        pass
    harness.processor.process_plain_text_document.assert_called_once()
    assert not harness.processor.process_plain_text_document.call_args.kwargs.get("source_lines")


async def test_an_uploaded_json_file_is_still_read_by_the_json_parser(harness: Harness) -> None:
    harness.graph.get_document.return_value["connectorName"] = "KNOWLEDGE_BASE"
    harness.graph.get_document.return_value["recordType"] = "FILE"
    await harness.run("fixtures.json", b'{"name": "x"}')

    harness.json.parse.assert_awaited_once()
    assert harness.json.parse.await_args.args[0] == b'{"name": "x"}'


@pytest.mark.parametrize("name", ["values.yaml", "values.yml"])
async def test_a_yaml_file_in_a_repository_is_indexed_as_its_own_lines(
    harness: Harness, name: str
) -> None:
    await harness.run(name, b"name: x\n# kept\n")

    harness.yaml.parse.assert_not_awaited()
    assert not harness.parsed_as_markdown()
    assert [b.data for b in _Pipeline.applied[0].record.block_containers.blocks] == ["name: x\n# kept"]
    assert [b.format for b in _Pipeline.applied[0].record.block_containers.blocks] == [DataFormat.CODE]


async def test_a_repository_csv_gets_the_csv_parsers_own_limits_not_the_code_limit(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row limit an uploaded CSV gets applies; the code size limit does not."""
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 16)
    monkeypatch.setenv("MAX_TABLE_ROWS_FOR_LLM", "3")
    parser = CSVParser(config_service=MagicMock())
    parser.detect_headers_with_llm = AsyncMock(
        return_value=CSVHeaderDetection(
            has_headers=True, num_header_rows=1, confidence="high", reasoning="first row"
        )
    )
    parser.get_table_summary = AsyncMock(return_value="six customers")
    parser.get_rows_text = AsyncMock(return_value=[])
    harness.processor.parsers[ExtensionTypes.CSV.value] = parser
    rows = "".join(f"{i},customer {i}\n" for i in range(6))

    events = await harness.run("customers.csv", ("id,name\n" + rows).encode())

    assert events == DONE
    assert not harness.parsed_as_markdown()
    # Six rows is over the limit of three, so no row was sent to the LLM.
    parser.get_rows_text.assert_not_awaited()
    container = _Pipeline.applied[0].record.block_containers
    assert [b.data["row_natural_language_text"] for b in container.blocks] == [
        f"id: {i}, name: customer {i}" for i in range(6)
    ]


# -- generated and unreadable files are skipped, with a reason ----------------


@pytest.mark.parametrize(
    "name", ["package-lock.json", "yarn.lock", "pnpm-lock.yaml", "app.min.js", "site.min.css"]
)
async def test_a_generated_file_is_marked_not_supported_and_never_parsed(
    harness: Harness, name: str
) -> None:
    events = await harness.run(name, b'{"lockfileVersion": 3}')

    assert events == DONE
    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert "generated file" in write["reason"]
    assert not harness.parsed_as_markdown()
    assert not harness.parsed_as_code()
    harness.json.parse.assert_not_awaited()
    harness.yaml.parse.assert_not_awaited()


async def test_a_skipped_file_loses_the_content_it_had_indexed(harness: Harness) -> None:
    calls: list[str] = []
    harness.graph.update_node.side_effect = lambda *a: calls.append(
        "status" if "indexingStatus" in a[2] else f"detach={a[2]['virtualRecordId']}"
    ) or True
    harness.pipeline.release_abandoned_virtual_record.side_effect = lambda o, v: calls.append(f"release={o}/{v}")

    assert await harness.run("package-lock.json", b"{}") == DONE

    # Detached before the purges, which keep anything a record still references.
    assert calls == ["detach=None", "release=org-1/vr-1", "status"]


async def test_a_failed_purge_of_a_skipped_file_propagates(harness: Harness) -> None:
    harness.pipeline.release_abandoned_virtual_record.side_effect = RuntimeError("qdrant down")

    with pytest.raises(Exception, match="qdrant down"):
        await harness.run("package-lock.json", b"{}")
    assert harness.status_writes() == []


async def test_line_delimited_json_is_marked_not_supported(harness: Harness) -> None:
    events = await harness.run("events.ndjson", b'{"a": 1}\n{"a": 2}\n')

    assert events == DONE
    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert ".ndjson" in write["reason"]
    assert not harness.parsed_as_markdown()
    harness.json.parse.assert_not_awaited()


async def test_binary_content_under_a_text_name_is_marked_not_supported(harness: Harness) -> None:
    events = await harness.run("backup.txt", b"SQLite format 3\x00" + b"\x00\x01" * 64)

    assert events == DONE
    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert "binary data" in write["reason"]
    assert not harness.parsed_as_markdown()


# -- the text fallback is capped ----------------------------------------------


async def test_an_oversized_text_file_is_marked_too_large_and_never_reaches_markdown(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024 * 1024)
    content = b"INSERT INTO t VALUES (1);\n" * 60_000
    size = len(content)
    assert size > engine.MAX_FILE_SIZE_BYTES

    events = await harness.run("dump.sql", content)

    assert events == DONE
    assert not harness.parsed_as_markdown()
    harness.md.extract_and_replace_images.assert_not_called()
    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert "1.5 MB" in write["reason"]
    assert "up to 1 MB" in write["reason"]
    assert "CODE_FILE_MAX_SIZE_MB" in write["reason"]
    assert write["reason"].endswith("and then choose Index all on the repository.")
    # The log names the record (never the file name) and its size, so an operator can find it.
    assert "rec-1" in harness.log_lines() and "dump.sql" not in harness.log_lines()
    assert str(size) in harness.log_lines()


async def test_oversized_source_is_marked_too_large_without_being_parsed(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024)

    events = await harness.run("big.py", b"x = 1\n" * 1024)

    assert events == DONE
    assert not harness.parsed_as_code()
    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert "CODE_FILE_MAX_SIZE_MB" in write["reason"]


async def test_a_small_text_file_with_no_grammar_in_a_repository_keeps_its_lines(
    harness: Harness,
) -> None:
    events = await harness.run("deploy.fish", b"#!/bin/sh\n * a star line\necho deploying\n")

    assert events == DONE
    harness.md.parse_to_blocks.assert_not_awaited()
    assert [b.data for b in _Pipeline.applied[0].record.block_containers.blocks] == ["#!/bin/sh\n * a star line\necho deploying"]
    assert harness.status_writes() == []
    assert len(_Pipeline.applied) == 1


@pytest.mark.parametrize(("name", "content", "data_format"), [
    ("deploy.fish", b"#!/bin/sh\necho deploying\n", DataFormat.TXT),
    ("LICENSE", b"MIT License\n\nCopyright (c) 2024\n", DataFormat.TXT),
    ("globals.css", b"body {\n  margin: 0;\n}\n", DataFormat.CODE),
])
async def test_only_a_repository_data_file_read_as_lines_is_marked_code(
    harness: Harness, name: str, content: bytes, data_format: DataFormat,
) -> None:
    """Scripts and licence text keep a sentence point per line (exact lookups); CSS, like JSON and YAML, is packed."""
    assert await harness.run(name, content) == DONE
    assert {b.format for b in _Pipeline.applied[0].record.block_containers.blocks} == {data_format}


async def test_a_markdown_file_in_a_repository_keeps_the_markdown_reader(harness: Harness) -> None:
    await harness.run("README.md", b"# Title\n\ntext\n")

    harness.md.parse_to_blocks.assert_awaited_once()


async def test_an_uploaded_small_text_file_with_no_grammar_still_falls_back_to_text_parsing(
    uploaded: Harness,
) -> None:
    events = await uploaded.run("deploy.fish", _MENTIONS_A_PICTURE)

    assert events == DONE
    _indexed_as_its_own_text(uploaded, DataFormat.TXT)


async def test_source_with_a_grammar_still_goes_to_the_code_parser(harness: Harness) -> None:
    events = await harness.run("main.py", b"def main():\n    return 1\n")

    assert events == DONE
    assert harness.parsed_as_code()
    assert not harness.parsed_as_markdown()
    assert len(_Pipeline.applied) == 1


# -- a skipped file is finished, not stuck ------------------------------------


async def test_a_skipped_file_leaves_no_parse_marked_in_progress(harness: Harness) -> None:
    """The parsing-service path marks parsingStatus IN_PROGRESS before it hands
    the file over. A skip that left it there, with processingStartedAt cleared,
    read as a crashed parse, and stale recovery republished the record for ever."""
    harness.graph.get_document.return_value["parsingStatus"] = ProgressStatus.IN_PROGRESS.value

    await harness.run("package-lock.json", b"{}")

    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert write["parsingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert write["processingStartedAt"] is None


async def test_a_skip_does_not_overwrite_a_parse_that_already_finished(harness: Harness) -> None:
    harness.graph.get_document.return_value["parsingStatus"] = ProgressStatus.COMPLETED.value

    await harness.run("package-lock.json", b"{}")

    (write,) = harness.status_writes()
    assert "parsingStatus" not in write


# -- uploads are not filtered -------------------------------------------------


@pytest.fixture
def uploaded(harness: Harness) -> Harness:
    """The same code path, reached by a source file someone uploaded."""
    harness.graph.get_document.return_value["recordType"] = "FILE"
    harness.graph.get_document.return_value["connectorName"] = "KNOWLEDGE_BASE"
    return harness


async def test_an_uploaded_minified_script_is_still_parsed_as_source(uploaded: Harness) -> None:
    events = await uploaded.run("app.min.js", b"function a(){return 1}")

    assert events == DONE
    assert uploaded.parsed_as_code()
    assert uploaded.status_writes() == []


async def test_an_uploaded_shell_script_over_the_code_limit_is_still_read_as_text(
    uploaded: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024)

    events = await uploaded.run("deploy.fish", b"echo deploying\n" * 1024)

    assert events == DONE
    assert not uploaded.parsed_as_markdown()
    assert len(_Pipeline.applied) == 1
    assert uploaded.status_writes() == []


async def test_uploaded_source_over_the_code_limit_is_refused_as_before(
    uploaded: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024)

    await uploaded.run("big.py", b"x = 1\n" * 1024)

    assert not uploaded.parsed_as_code()
    (write,) = uploaded.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert write["reason"].endswith("and then upload it again.")


# -- the event loop keeps turning ---------------------------------------------


def _large_python_source(target_bytes: int) -> bytes:
    parts: list[str] = []
    size = 0
    index = 0
    while size < target_bytes:
        part = (
            f"class Service{index}:\n"
            f"    def handle_{index}(self, value: int) -> int:\n"
            f"        total = 0\n"
            f"        for k in range(value):\n"
            f"            total += k * {index}\n"
            f"        return total\n\n\n"
        )
        parts.append(part)
        size += len(part)
        index += 1
    return "".join(parts).encode()


async def test_the_event_loop_keeps_ticking_while_a_large_source_file_is_parsed(
    harness: Harness,
) -> None:
    """The tree-sitter parse used to run on the loop itself, so nothing else on
    it ran until the parse returned: this heartbeat ticked zero times.

    Counting ticks rather than timing them keeps this stable on a busy runner:
    a blocked loop gives exactly zero, a free one gives dozens.
    """
    harness.processor.parsers[ExtensionTypes.CODE.value] = CodeFileParser()
    source = _large_python_source(1024 * 1024)
    ticks = 0
    running = True

    async def heartbeat() -> None:
        nonlocal ticks
        while running:
            await asyncio.sleep(0.01)
            ticks += 1

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0)
    started = time.perf_counter()
    try:
        ticks = 0
        events = await harness.run("services.py", source)
        ticks_during_parse = ticks
    finally:
        running = False
        await beat
    elapsed = time.perf_counter() - started

    assert events == DONE
    assert _Pipeline.applied[0].record.block_containers.blocks
    assert ticks_during_parse >= 3, (
        f"the event loop ticked {ticks_during_parse} time(s) in the {elapsed:.2f}s the parse took"
    )


# -- a file that no longer has blocks loses the old ones (R-9) ---------------


async def test_an_emptied_code_file_loses_its_previous_blocks(harness: Harness) -> None:
    harness.code.parse_to_blocks_off_loop = AsyncMock(return_value=BlocksContainer(blocks=[]))

    events = await harness.run("legacy_metrics.py", b"")

    assert events == DONE
    harness.graph.delete_blocks_for_records.assert_awaited_once_with(["rec-1"])
    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.EMPTY.value


async def test_a_code_file_that_is_now_skipped_loses_its_previous_blocks(harness: Harness) -> None:
    events = await harness.run("app.min.js", b"function a(){}")

    assert events == DONE
    harness.graph.delete_blocks_for_records.assert_awaited_once_with(["rec-1"])


# -- dense and minified files (P-4) -------------------------------------------


_MENTIONS_A_PICTURE = b"# ![x](https://pictures.example/a.png)\n# <img src='https://pictures.example/b.png'>\n"


def _indexed_as_its_own_text(harness: Harness, data_format: DataFormat) -> None:
    """As Markdown, the pictures its text mentions would be downloaded."""
    assert not harness.parsed_as_markdown()
    harness.md.extract_and_replace_images.assert_not_called()
    blocks = _Pipeline.applied[0].record.block_containers.blocks
    assert [(b.data, b.format) for b in blocks] == [(_MENTIONS_A_PICTURE.decode().rstrip("\n"), data_format)]


async def test_a_file_with_too_many_definitions_is_indexed_as_text_not_as_graph(
    harness: Harness,
) -> None:
    # The parser declines a file past its block cap.
    harness.code.parse_to_blocks_off_loop = AsyncMock(return_value=None)

    events = await harness.run("tables.py", _MENTIONS_A_PICTURE)

    assert events == DONE
    _indexed_as_its_own_text(harness, DataFormat.CODE)
    harness.graph.delete_blocks_for_records.assert_awaited_once_with(["rec-1"])
    assert harness.status_writes() == []


async def test_a_minified_bundle_without_a_telling_name_is_skipped_unparsed(
    harness: Harness,
) -> None:
    bundle = b"!function(w){" + b"function a(t){return t}r.k=a;" * 2000 + b"}(window);"

    events = await harness.run("embed.js", bundle)

    assert events == DONE
    assert not harness.parsed_as_code()
    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert "generated file" in write["reason"]


@pytest.mark.parametrize("written", [True, False], ids=["written", "matched_nothing"])
async def test_a_skipped_code_file_is_noted_as_skipped_after_its_status_write(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, written: bool
) -> None:
    from app.utils import indexing_timing as timing

    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024 * 1024)
    timeline, token = timing.begin_record("rec-1")
    at_write: list[tuple[object, object]] = []

    async def update_node(_key, _collection, updates) -> bool:
        if "indexingStatus" not in updates:
            return True  # the detach of the skipped file's virtual record
        at_write.append((updates["indexingStatus"], timeline.facts.get("reason")))
        return written  # False: the status write matched no record; the file is still not indexed

    harness.graph.update_node.side_effect = update_node
    try:
        await harness.run("dump.sql", b"INSERT INTO t VALUES (1);\n" * 60_000)
        noted = dict(timeline.facts)
    finally:
        timing.end_record(timeline, token, outcome="ok")
    assert at_write == [(ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, None)]  # not yet noted when the status is written
    assert (noted.get("outcome"), noted.get("reason")) == ("skipped", "code_file_skipped")
    assert harness.status_writes()


# -- a repository's data files read as lines keep the size and binary limits ------------------------------------


@pytest.mark.parametrize("name", ["big.json", "big.yaml", "big.yml"])
async def test_an_oversized_repository_data_file_is_skipped_not_indexed_as_lines(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024)

    events = await harness.run(name, b'{"a": 1}\n' * 400)

    assert events == DONE
    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert "CODE_FILE_MAX_SIZE_MB" in write["reason"]
    assert _Pipeline.applied == []
    harness.json.parse.assert_not_awaited()


@pytest.mark.parametrize("name", ["bin.json", "bin.yaml"])
async def test_a_binary_repository_data_file_is_skipped_not_decoded(harness: Harness, name: str) -> None:
    events = await harness.run(name, b"\x00\x01\x02" * 100)

    assert events == DONE
    (write,) = harness.status_writes()
    assert write["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
    assert "binary data" in write["reason"]
    assert _Pipeline.applied == []


async def test_a_repository_data_file_inside_the_limit_is_still_indexed_as_lines(
    harness: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024)

    assert await harness.run("small.json", b'{\n  "a": 1\n}\n') == DONE
    assert [b.data for b in _Pipeline.applied[0].record.block_containers.blocks] == ['{\n  "a": 1\n}']


async def test_an_uploaded_large_json_keeps_the_json_parser_and_no_repository_limit(
    uploaded: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine, "MAX_FILE_SIZE_BYTES", 1024)

    await uploaded.run("big.json", b'{"a": 1}\n' * 400)

    uploaded.json.parse.assert_awaited_once()


def test_the_skip_helper_is_what_the_text_fallback_applies() -> None:
    assert repository_text_skip(b"plain\n") is None
    assert repository_text_skip(b"\x00" * 10).skip_cause.value == "binary"
