"""A repository connector's tsconfig.json reaches the edge build the way production stores it: as its own lines.

Drives the real route: Processor.process_code_document for a GitHub CODE_FILE record (plan_code_file -> STRUCTURED ->
as_lines -> process_plain_text_document -> plain_text_to_blocks), the record serialised the way the blob store keeps it,
facts_from_blob_record, then a full edge build reading it through the facts source (_load_ts_configs -> TsConfigs).
"""
from __future__ import annotations

import threading

import pytest

from app.models.blocks import DataFormat
from app.modules.code_graph import facts_source
from app.modules.code_graph.facts_source import (
    _source_text,
    facts_from_blob_record,
    structured_fields_from_source,
)
from app.modules.code_graph.ts_config import TsConfigs
from app.modules.parsers.json.json_parser import JSONParser
from app.modules.parsers.text.plain_text_parser import plain_text_to_blocks
from app.modules.transformers.blob_storage import clean_stored_record
from tests.unit.events.test_processor_code_files import Harness, _Pipeline
from tests.unit.modules.code_graph.test_ts_config_paths import (
    _build,
    _import_targets,
    _repo,
)

# JSONC, as tsconfig.json usually is: a comment and a trailing comma.
TSCONFIG = (b'{\n  // aliases for the web app\n  "compilerOptions": {\n    "target": "es2020",\n'
            b'    "baseUrl": ".",\n    "paths": {\n      "@/*": ["./*"],\n    },\n  },\n}\n')


@pytest.fixture(autouse=True)
def _restore_pipeline_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_stored_blob` resets another module's class attribute; put it back after each test."""
    monkeypatch.setattr(_Pipeline, "applied", _Pipeline.applied)


async def _stored_blob(name: str, content: bytes, connector: str = "GITHUB") -> dict:
    """The record blob production stores for *content* indexed by *connector* (BlobStorage: model_dump + clean)."""
    _Pipeline.applied = []
    harness = Harness()
    harness.graph.get_document.return_value["connectorName"] = connector
    harness.json.parse = JSONParser().parse   # the real reader, for the route that reaches it
    await harness.run(name, content)
    record = _Pipeline.applied[0].record
    return clean_stored_record(record.model_dump(mode="json", exclude_none=True, exclude={"edition_fields"}))


@pytest.mark.asyncio
async def test_a_repository_tsconfig_is_stored_as_its_own_lines() -> None:
    blob = await _stored_blob("tsconfig.json", TSCONFIG)
    blocks = blob["block_containers"]["blocks"]
    assert [b["format"] for b in blocks] == [DataFormat.CODE.value]   # the repository route, not the JSON parser


@pytest.mark.asyncio
async def test_a_repository_tsconfig_gives_the_build_its_settings() -> None:
    fields = facts_from_blob_record("cfg", await _stored_blob("tsconfig.json", TSCONFIG)).data_fields()
    assert fields.get("compilerOptions.baseUrl") == "."
    assert fields.get("compilerOptions.paths.@/*") == "./*"


@pytest.mark.asyncio
async def test_a_build_places_an_alias_import_by_a_repository_tsconfig() -> None:
    blob = await _stored_blob("tsconfig.json", TSCONFIG)
    graph = await _repo({})
    graph.code_files["cfg"] = "web/tsconfig.json"
    graph.blobs["cfg"] = blob
    result = await _build(graph)
    assert result.ts_configs_unread == 0
    assert _import_targets(graph) == {"web/lib/http.ts"}   # without the config: web/src/lib/http.ts


# -- the line blocks give back the file the compiler reads --------------------------------------------------------

@pytest.mark.asyncio
async def test_a_config_larger_than_one_window_and_a_line_longer_than_one_are_read_whole() -> None:
    many = ", ".join(f'"./pkg{i}/*"' for i in range(400)).encode()        # one line of ~5 KB: split mid-line
    pad = b"".join(b'    "x%d": true,\n' % i for i in range(400))            # ~6 KB of lines: several windows
    source = (b'{\n  "compilerOptions": {\n' + pad + b'    "baseUrl": ".",\n\n\n'
              b'    "paths": {"@/*": [' + many + b']}\n  }\n}\n')
    blob = await _stored_blob("tsconfig.json", source)
    assert len(blob["block_containers"]["blocks"]) > 2
    fields = facts_from_blob_record("cfg", blob).data_fields()
    assert fields["compilerOptions.baseUrl"] == "."
    assert fields["compilerOptions.paths.@/*"].split(", ") == [f"./pkg{i}/*" for i in range(400)]


@pytest.mark.asyncio
async def test_a_broken_repository_config_is_counted_unread() -> None:
    graph = await _repo({})
    graph.code_files["cfg"] = "web/tsconfig.json"
    graph.blobs["cfg"] = await _stored_blob("tsconfig.json", b'{"compilerOptions": {,,}\n')
    result = await _build(graph)
    assert result.ts_configs_unread == 1
    assert _import_targets(graph) == {"web/src/lib/http.ts"}   # today's rules


@pytest.mark.asyncio
async def test_a_repository_config_extending_another_and_a_jsconfig_are_read() -> None:
    graph = await _repo({})
    graph.code_files["base"] = "tsconfig.base.json"
    graph.blobs["base"] = await _stored_blob("tsconfig.base.json",
                                             b'{\n  "compilerOptions": {"paths": {"@/*": ["./web/alt/*"]}}\n}\n')
    graph.code_files["cfg"] = "web/jsconfig.json"
    graph.blobs["cfg"] = await _stored_blob("jsconfig.json", b'{\n  // inherits paths\n  "extends": "../tsconfig.base.json"\n}\n')
    result = await _build(graph)
    assert result.ts_configs_unread == 0
    assert _import_targets(graph) == {"web/alt/lib/http.ts"}


@pytest.mark.asyncio
async def test_a_json_parsed_config_still_reads_as_before() -> None:
    """The same bytes uploaded outside a repository share a blob holding the JSON parser's parse."""
    blob = await _stored_blob("tsconfig.json", b'{"compilerOptions": {"baseUrl": "src"}}', connector="KNOWLEDGE_BASE")
    facts = facts_from_blob_record("cfg", blob)
    assert facts.source_text is None
    assert facts.data_fields() == {"compilerOptions.baseUrl": "src"}


# -- reading the stored lines is exact, safe and lazy ----------------------------------------------------------

def _blob_of(text: str, data_format: DataFormat = DataFormat.CODE) -> dict:
    container = plain_text_to_blocks(text, data_format)
    return {"block_containers": container.model_dump(mode="json", exclude_none=True)}


@pytest.mark.parametrize("text", [
    '{\n  "a": 1,\n\n\n  "b": 2\n}',                                     # blank lines inside a window
    "\n\n{\r\n  // c\r\n  \"a\": 1\r\n}",                                 # leading blank lines, CRLF
    "{\n" + "".join(f'  "k{i}": {i},\n' for i in range(600)) + '  "z": 0\n}',   # many windows
    '{"p": [' + ",".join(f'"./pkg{i}/*"' for i in range(900)) + "]}",      # one minified line, no spaces
    '{"p": "' + "x " * 3000 + '"}',                                       # one long line cut at spaces
    "{\n" + "\n" * 9000 + '"a": 1}',                                     # a window of blank lines dropped
], ids=["blank-lines", "crlf-leading-blank", "many-windows", "minified-no-spaces", "long-line-spaces", "blank-window"])
def test_the_line_blocks_give_back_the_file(text: str) -> None:
    assert facts_from_blob_record("cfg", _blob_of(text)).source_text == text.rstrip("\n")


@pytest.mark.asyncio
async def test_a_minified_config_longer_than_a_window_reads_whole() -> None:
    """A one-line tsconfig with no spaces is cut mid-token: the pieces must join with no line break."""
    targets = [f"./pkg{i}/*" for i in range(600)]
    source = ('{"compilerOptions":{"baseUrl":".","paths":{"@/*":[' + ",".join(f'"{t}"' for t in targets) + "]}}}").encode()
    blob = await _stored_blob("tsconfig.json", source)
    assert len(blob["block_containers"]["blocks"]) > 1
    fields = facts_from_blob_record("cfg", blob).data_fields()
    assert fields["compilerOptions.paths.@/*"].split(", ") == targets


def test_a_deeply_nested_config_is_unread_not_a_crash() -> None:
    blob = _blob_of("[" * 200_000 + "]" * 200_000)   # the route skips such a file; an older blob may hold one
    assert facts_from_blob_record("cfg", blob).data_fields() == {}


def test_a_byte_order_mark_does_not_hide_the_settings() -> None:
    """The JSON route drops a BOM (decode_text); a str buffer reaching the lines route may keep one."""
    blob = _blob_of('\ufeff{"compilerOptions": {"baseUrl": "src"}}')
    assert facts_from_blob_record("cfg", blob).data_fields() == {"compilerOptions.baseUrl": "src"}


def test_loading_a_lines_blob_does_not_parse_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a tsconfig reader parses: every other non-code blob a build loads is left as it is."""
    def boom(_text: str) -> dict:
        raise AssertionError("parsed eagerly")
    monkeypatch.setattr(facts_source, "structured_fields_from_source", boom)
    facts = facts_from_blob_record("cfg", _blob_of('{"a": 1}'))
    assert facts.source_text == '{"a": 1}'


def test_two_configs_read_their_own_settings() -> None:
    one = facts_from_blob_record("a", _blob_of('{"compilerOptions": {"baseUrl": "a"}}'))
    two = facts_from_blob_record("b", _blob_of('{"compilerOptions": {"baseUrl": "b"}}'))
    assert (one.data_fields(), two.data_fields()) == ({"compilerOptions.baseUrl": "a"}, {"compilerOptions.baseUrl": "b"})


def test_a_txt_line_blob_reads_like_a_code_one() -> None:
    """Repository blobs stored between #7071 and #7279 hold `txt` line blocks."""
    text = "{\n" + "".join(f'  "k{i}": {i},\n' for i in range(400)) + '  "compilerOptions": {"baseUrl": "src"}\n}'
    blob = _blob_of(text, DataFormat.TXT)
    assert len(blob["block_containers"]["blocks"]) > 1
    assert facts_from_blob_record("cfg", blob).data_fields()["compilerOptions.baseUrl"] == "src"


def test_a_config_blob_with_no_blocks_is_unread_not_a_crash() -> None:
    assert facts_from_blob_record("cfg", {"block_containers": {"blocks": []}}).data_fields() == {}


@pytest.mark.parametrize("text", [
    '{"compilerOptions": {"baseUrl": ' + "9" * 5000 + "}}",       # int over the digit limit: ValueError, not JSONDecodeError
    '{"compilerOptions": {"baseUrl": "\\ud800"}}',                 # a lone surrogate escape: valid JSON, not encodable
], ids=["huge-int", "lone-surrogate"])
def test_a_config_python_cannot_hold_is_unread_not_a_crash(text: str) -> None:
    assert facts_from_blob_record("cfg", _blob_of(text)).data_fields() == {}


@pytest.mark.asyncio
async def test_a_build_survives_a_config_with_a_lone_surrogate() -> None:
    graph = await _repo({})
    graph.code_files["cfg"] = "web/tsconfig.json"
    graph.blobs["cfg"] = _blob_of('{"compilerOptions": {"baseUrl": "\\ud800"}}')
    result = await _build(graph)
    assert result.ts_configs_unread == 1
    assert _import_targets(graph) == {"web/src/lib/http.ts"}


def test_a_block_without_a_line_number_starts_a_new_line() -> None:
    """A block of unknown place is set on a new line, so a `//` comment before it cannot swallow it."""
    blocks = [{"format": "code", "data": '{"a": 1, // c'}, {"format": "code", "data": '"b": 2}'}]
    assert structured_fields_from_source(_source_text(blocks)) == {"a": "1", "b": "2"}


@pytest.mark.asyncio
async def test_configs_are_parsed_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []
    real = facts_source.structured_fields_from_source

    def spy(text: str) -> dict:
        seen.append(threading.get_ident())
        return real(text)
    monkeypatch.setattr(facts_source, "structured_fields_from_source", spy)
    merged: list[int] = []
    real_merge = TsConfigs._merge
    monkeypatch.setattr(TsConfigs, "_merge", lambda self, *a: merged.append(threading.get_ident()) or real_merge(self, *a))
    graph = await _repo({})
    graph.code_files["cfg"] = "web/tsconfig.json"
    graph.blobs["cfg"] = await _stored_blob("tsconfig.json", TSCONFIG)
    result = await _build(graph)
    assert result.ts_configs_unread == 0
    assert seen and threading.get_ident() not in seen
    assert merged and threading.get_ident() not in merged   # extends chains are merged off the loop too
