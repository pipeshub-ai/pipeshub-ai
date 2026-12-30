"""The Folder connector files a file by its extension, through the file-type registry, before any OS guess.

The table below is the golden routing: the extensions a large C++ monorepo sync carries in numbers,
plus the types this routing was widened for. Each row is the record type the file gets,
the mime stored on it, and the reader the indexer picks for that record.

- ``code:<language>``: a CODE_FILE the code parser reads. A grammar language is parsed into symbols; a
  language without one (``LINE_LANGUAGES``) is read as line-spanned blocks, so ``read_code`` can open it.
- ``txt`` / ``html`` / ...: a FILE the text or structured reader takes.
"""

# ruff: noqa: ANN201, ANN202

from __future__ import annotations

import mimetypes
import os
import sys
import types
from unittest.mock import AsyncMock, patch

import pytest

from app.config import file_types
from app.config.constants.arangodb import MimeTypes
from app.connectors.sources.local_folder import connector as folder_connector
from app.models.entities import RecordType
from app.modules.parsers.code_parser import engine
from app.modules.parsers.code_parser.code_file_parser import CodeFileParser
from app.modules.parsers.code_parser.routing import CodeFileRoute, plan_code_file
from tests.unit.connectors.sources.local_folder.harness import (
    FilterCollection,
    make_connector,
    mod,
)

CODE, FILE = RecordType.CODE_FILE.value, RecordType.FILE.value

# ext -> (record type, reader). The mime is checked separately: a FILE is stored as text/plain unless its
# type owns a mime (html, json, md, yaml, csv); a CODE_FILE's mime is not trusted and is text/plain.
GOLDEN: dict[str, tuple[str, str]] = {
    # grammar code
    "cc": (CODE, "code:cpp"), "h": (CODE, "code:cpp"), "js": (CODE, "code:javascript"),
    "java": (CODE, "code:java"), "ts": (CODE, "code:typescript"), "rs": (CODE, "code:rust"),
    "py": (CODE, "code:python"), "c": (CODE, "code:c"), "php": (CODE, "code:php"),
    "hpp": (CODE, "code:cpp"), "cpp": (CODE, "code:cpp"), "mjs": (CODE, "code:javascript"),
    "cs": (CODE, "code:csharp"), "swift": (CODE, "code:swift"), "rb": (CODE, "code:ruby"),
    # symbols-only grammars (CG32 S2): text before
    "sql": (CODE, "code:sql"), "pl": (CODE, "code:perl"), "sh": (CODE, "code:bash"),
    # source with no grammar: still a CODE_FILE, read as line spans
    "mm": (CODE, "code:objective-cpp"), "m": (CODE, "code:objective-c"),
    "gn": (CODE, "code:gn"), "gni": (CODE, "code:gn"),
    "mojom": (CODE, "code:mojom"), "test-mojom": (CODE, "code:mojom"),
    "idl": (CODE, "code:idl"), "webidl": (CODE, "code:idl"),
    "proto": (CODE, "code:protobuf"), "pdl": (CODE, "code:pdl"), "grdp": (CODE, "code:grdp"),
    # text the OS table guessed a type for that the indexer cannot read
    "xml": (FILE, "txt"), "css": (FILE, "txt"), "toml": (FILE, "txt"), "patch": (FILE, "txt"),
    "diff": (FILE, "txt"), "grd": (FILE, "txt"),
    "bat": (FILE, "txt"), "rst": (FILE, "txt"), "scss": (FILE, "txt"),
    # text that was already read as text
    "txt": (FILE, "txt"), "sha1": (FILE, "txt"), "xtb": (FILE, "txt"), "xht": (FILE, "html"),
    "headers": (FILE, "txt"), "icon": (FILE, "txt"), "glif": (FILE, "txt"), "data": (FILE, "txt"),
    "xhtml": (FILE, "html"), "chromium": (FILE, "txt"), "snap": (FILE, "txt"), "test": (FILE, "txt"),
    "golden": (FILE, "txt"), "in": (FILE, "txt"), "info": (FILE, "txt"),
    "orig": (FILE, "txt"), "tmpl": (FILE, "txt"), "stderr": (FILE, "txt"), "out": (FILE, "txt"),
    "filter": (FILE, "txt"), "bzl": (FILE, "txt"), "onc": (FILE, "txt"), "pbtxt": (FILE, "txt"),
    "ini": (FILE, "txt"), "star": (FILE, "txt"), "template": (FILE, "txt"), "expected": (FILE, "txt"),
    "plist": (FILE, "txt"), "textproto": (FILE, "txt"), "bazel": (FILE, "txt"), "json5": (FILE, "txt"),
    "nc": (FILE, "txt"), "webmanifest": (FILE, "txt"), "cfg": (FILE, "plain_text"),
    # structured readers keep their own
    "html": (FILE, "html"), "htm": (FILE, "html"), "json": (FILE, "json"), "md": (FILE, "md"),
    "yaml": (FILE, "yaml"), "yml": (FILE, "yaml"), "csv": (FILE, "csv"),
}

TEXT_PLAIN = "text/plain"

BODY = "line one\nline two\n\nline four\n"


@pytest.fixture
def env(tmp_path):
    root = (tmp_path / "ws").resolve()
    root.mkdir()
    c, graph, sync = make_connector(root)
    patcher = patch.object(mod, "load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection())))
    patcher.start()
    yield types.SimpleNamespace(root=root, graph=graph, c=c, sync=sync)
    patcher.stop()


def _reader(rec, content: bytes) -> str:
    name = rec.record_name
    ext = rec.extension
    if rec.record_type == CODE:
        plan = plan_code_file(name, rec.file_path, ext, content, repository_file=True)
        if plan.route is not CodeFileRoute.CODE:
            return f"{plan.route.value}"
        return f"code:{plan.parser}"
    gate = file_types.gate_decision(
        mime=rec.mime_type, extension=ext, record_name=name, is_code_file=False, code_file_extension=None,
    )
    if not gate.supported:
        return "unsupported"
    dispatch = file_types.labels_route(ext, rec.mime_type, record_name=name)
    return dispatch.route.value if dispatch else "none"


async def _sync(env, names: list[str]):
    for name in names:
        (env.root / name).write_text(BODY)
    await env.c.run_sync()
    return env.graph.records


async def test_every_extension_is_filed_and_read_as_the_registry_says(env):
    records = await _sync(env, [f"f.{ext}" for ext in GOLDEN])
    wrong = {}
    for ext, (record_type, reader) in GOLDEN.items():
        rec = records.get(f"f.{ext}")
        got = None if rec is None else (rec.record_type, _reader(rec, BODY.encode()), rec.mime_type)
        if got is None or got[:2] != (record_type, reader):
            wrong[ext] = {"want": (record_type, reader), "got": got}
        elif file_types.mime_for_extension(ext) is not None and got[2] != TEXT_PLAIN:
            wrong[ext] = {"want": TEXT_PLAIN, "got": got}
    assert not wrong, "\n".join(f"{k}: {v}" for k, v in wrong.items())


async def test_the_os_mime_table_cannot_override_the_registry(env):
    """An OS table that guesses something for every name changes no extension the registry knows."""
    hostile = lambda _name, strict=True: ("application/x-hostile", None)  # noqa: E731
    with patch.object(mimetypes, "guess_type", hostile), patch.object(folder_connector.mimetypes, "guess_type", hostile):
        records = await _sync(env, [f"f.{ext}" for ext in GOLDEN])
    for ext, (record_type, _reader_name) in GOLDEN.items():
        rec = records[f"f.{ext}"]
        if file_types.mime_for_extension(ext) is not None:
            assert rec.record_type == record_type, ext
            assert rec.mime_type == TEXT_PLAIN, ext


async def test_an_extension_the_registry_does_not_know_still_takes_the_os_guess(env):
    records = await _sync(env, ["f.zzqx"])
    assert records["f.zzqx"].mime_type == TEXT_PLAIN  # unknown to both: text
    with patch.object(folder_connector.mimetypes, "guess_type", lambda _n, strict=True: ("application/x-zzqx", None)):
        assert folder_connector._mime("g.zzqx", "zzqx") == "application/x-zzqx"


# --- the line-spanned reader for source with no grammar ---------------------------------------------------

SOURCE = (
    "// header\n#import <Foundation/Foundation.h>\n\n"
    + "".join(f"@implementation Thing{i}\n- (void)run {{ [self go]; }}\n@end\n\n" for i in range(60))
)


@pytest.mark.parametrize("name", ["a.mm", "a.m", "BUILD.gn", "x.gni", "a.mojom", "a.idl", "a.proto", "a.pdl", "a.grdp"])
def test_a_source_without_a_grammar_parses_to_line_spans_that_tile_the_file(name):
    container = CodeFileParser().parse_to_blocks(SOURCE.encode(), name, name)
    assert container is not None and container.blocks
    spans = [b for b in container.blocks if b.data.get("kind") == "statements"]
    assert spans, "no line-spanned block"
    covered, line = [], 1
    for b in spans:
        start, end = b.data["start_line"], b.data["end_line"]
        assert start == line, f"gap or overlap before line {start}"
        line = end + 1
        covered.append(b.data["text"])
    assert "".join(covered) == SOURCE
    assert line - 1 == SOURCE.count("\n")
    assert all(b.data["end_line"] - b.data["start_line"] < engine.LINE_SPAN_MAX_LINES for b in spans)


def test_an_empty_source_without_a_grammar_has_no_blocks():
    assert not CodeFileParser().parse_to_blocks(b"", "a.gn", "a.gn").blocks


def test_a_line_language_is_one_the_registry_names():
    assert set(engine.LINE_LANGUAGES) == set(file_types.CODE_LANGUAGE_BY_EXTENSION.values())


# --- a record filed under an older build is filed again only when its reader changes ------------------------


def _as_stored_by_the_old_build(env, rel: str, record_type: str, mime: str):
    old = env.graph.records[rel]
    env.graph.records[rel] = old.model_copy(update={"record_type": RecordType(record_type), "mime_type": mime})


async def test_a_file_whose_reader_changed_is_refiled_and_one_with_the_same_reader_is_not(env):
    names = {"a.mm": SOURCE, "b.py": "x = 1\n", "c.cc": "int a;\n", "d.h": "int b;\n", "e.sh": "echo 1\n",
             "g.cfg": "a=1\n", "h.log": "l\n"}
    for name, body in names.items():
        (env.root / name).write_text(body)
    await env.c.run_sync()
    assert env.graph.records["a.mm"].record_type == CODE
    # What the previous build stored: the OS guess, and for .mm a type the indexer refused.
    _as_stored_by_the_old_build(env, "a.mm", FILE, "application/x-freemind")
    for rel, mime in {"c.cc": "text/x-c++src", "d.h": "text/x-chdr", "e.sh": "text/x-sh",
                      "g.cfg": TEXT_PLAIN, "h.log": TEXT_PLAIN}.items():
        env.graph.records[rel] = env.graph.records[rel].model_copy(update={"mime_type": mime})
    env.graph.new_calls.clear()
    await env.c.run_sync()
    assert env.graph.new_calls == [["a.mm"]]
    assert env.graph.records["a.mm"].record_type == CODE and env.graph.records["a.mm"].mime_type == TEXT_PLAIN
    env.graph.new_calls.clear()
    await env.c.run_sync()
    assert env.graph.new_calls == []


async def test_a_touched_file_with_identical_bytes_is_refiled_only_when_its_reader_changed(env):
    p = env.root / "a.mm"
    p.write_text(SOURCE)
    (env.root / "b.cc").write_text("int a;\n")
    await env.c.run_sync()
    _as_stored_by_the_old_build(env, "a.mm", FILE, "application/x-freemind")
    for path in (p, env.root / "b.cc"):
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    env.graph.new_calls.clear()
    await env.c.run_sync()
    assert env.graph.new_calls == [["a.mm"]]


async def test_source_the_code_rule_leaves_out_keeps_a_plain_record_and_loses_none(env):
    files = {"third_party/lib/node.idl": "interface Node {};\n", "third_party/lib/BUILD.gn": "group(\"a\") {}\n",
             "third_party/lib/a.proto": "message A {}\n", "src/ok.idl": "interface Ok {};\n"}
    for rel, body in files.items():
        (env.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (env.root / rel).write_text(body)
    with patch.object(folder_connector, "detect_language", lambda _name: None):
        await env.c.run_sync()  # the previous build: all of them plain records
    before = {k for k in files if k in env.graph.records}
    assert before == set(files)
    (env.root / "third_party/lib/node.idl").write_text("interface Node { attribute long x; };\n")  # edited since
    with patch.object(env.c, "_may_index_code", lambda entry, _name: (not entry.rel.startswith("third_party/"), types.SimpleNamespace(value="source"))):
        await env.c.run_sync()
    assert set(files) <= set(env.graph.records) and not env.graph.deleted
    assert env.graph.records["src/ok.idl"].record_type == CODE
    for rel in ("third_party/lib/node.idl", "third_party/lib/BUILD.gn", "third_party/lib/a.proto"):
        assert env.graph.records[rel].record_type == FILE and env.graph.records[rel].mime_type == TEXT_PLAIN, rel
    assert not env.graph.deleted


@pytest.mark.parametrize("ext", ["dat", "db", "gpx", "pot", "gdoc", "gslides", "gform", "cc", "h", "sh", "jpg", "log", "cfg", "pdf", "html"])
def test_the_registry_decides_the_mime_only_of_text_it_maps_to_one_reader(ext):
    assert file_types.mime_for_extension(ext) is None
    guessed = ("application/x-guess", None)
    with patch.object(folder_connector.mimetypes, "guess_type", lambda _n, strict=True: guessed):
        want = folder_connector._mime(f"x.{ext}", ext)
    assert want == MimeTypes.__members__[ext.upper()].value if ext.upper() in MimeTypes.__members__ else want == "application/x-guess"


@pytest.mark.parametrize("ext", ["mm", "m", "gn", "gni", "mojom", "idl", "proto", "pdl", "grdp", "toml", "xml", "css", "sql"])
def test_the_registry_decides_the_mime_of_what_it_maps_to_one_reader(ext):
    assert file_types.mime_for_extension(ext) == TEXT_PLAIN


# --- other connectors keep what they read ------------------------------------------------------------------

LINE_SPAN_EXTENSIONS = sorted(set(file_types.CODE_LANGUAGE_BY_EXTENSION))
MIMES = (None, "text/plain", "application/octet-stream", "unknown", "application/x-matlab", "application/zip")


@pytest.mark.parametrize("ext", LINE_SPAN_EXTENSIONS)
def test_a_file_of_another_connector_with_a_line_span_extension_is_read_as_before(ext):
    for mime in MIMES:
        assert file_types.gate_decision(
            mime=mime, extension=ext, record_name=f"f.{ext}", is_code_file=False, code_file_extension=None,
        ).supported == file_types.gate_decision(
            mime=mime, extension="zzqx", record_name="f.zzqx", is_code_file=False, code_file_extension=None,
        ).supported, (ext, mime)
        if mime == "text/plain":
            assert file_types.parse_format(mime, ext) == file_types.parse_format(mime, "zzqx") == "txt"
        assert file_types.parse_format(mime, ext) != "code", (ext, mime)


def test_a_repository_source_without_a_grammar_is_sent_to_the_parsing_service_as_code():
    assert file_types.parse_format("text/plain", file_types.LINE_SPAN_SERVICE_EXTENSION) == "code"
    assert file_types.parse_format("text/plain", "m") == "txt"


# --- the code parser's own language choice ----------------------------------------------------------------


async def test_the_code_parser_reads_a_name_with_no_extension_by_the_extension_it_is_given():
    parsed = await CodeFileParser().parse(SOURCE.encode(), "BUILD", {"extension": "gn"})
    assert parsed.metadata["language"] == "gn" and parsed.block_container.blocks
    assert (await CodeFileParser().parse(SOURCE.encode(), "BUILD", {"extension": "zzqx"})).metadata["language"] is None


# --- line spans -------------------------------------------------------------------------------------------


def test_a_lone_carriage_return_does_not_end_a_line():
    body = "".join(f"row {i}\rmore {i}\n" for i in range(200))
    parsed = engine.parse_code(body.encode(), "gn")
    for sym in parsed.symbols:
        assert sym.start_line == body.encode()[: sym.start_byte].count(b"\n") + 1
        assert sym.end_line == sym.start_line + sym.text.count("\n") - 1
    assert parsed.symbols[-1].end_line == body.count("\n")


def test_line_spans_do_work_linear_in_the_lines():
    def events(lines: int) -> int:
        body = ("x = 1\n" * lines).encode()
        count = 0

        def profile(_frame, event, _arg):
            nonlocal count
            if event in ("call", "c_call"):
                count += 1

        sys.setprofile(profile)
        try:
            engine.parse_code(body, "gn")
        finally:
            sys.setprofile(None)
        return count

    small, large = events(4000), events(16000)
    assert large <= small * 5, (small, large)  # four times the lines, nowhere near sixteen times the work


def test_a_proto_of_another_connector_stays_text_and_a_repository_one_goes_to_the_service_as_code_lines():
    for mime in (None, "text/plain", "application/octet-stream"):
        assert file_types.parse_format(mime, "proto") != "code", mime
    assert "proto" in file_types.CODE_LANGUAGE_BY_EXTENSION
    assert file_types.parse_format("text/plain", file_types.LINE_SPAN_SERVICE_EXTENSION) == "code"
