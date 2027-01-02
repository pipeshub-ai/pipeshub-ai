"""Parsing source files into blocks and deferred edge facts."""
import asyncio
import time

import pytest

from app.modules.parsers.code_parser import CodeFileParser, code_file_parser, engine
from app.modules.parsers.code_parser.engine import (
    MAX_FILE_SIZE_BYTES,
    decode_source,
    parse_code,
)
from app.modules.parsers.code_parser.languages import cython
from app.modules.parsers.text_decoding import decode_text
from tests.support.cpu_budget import thread_cpu

NESTED_PY = b'''
class Outer:
    class Inner:
        def run(self):
            return helper()

    def top(self):
        return 1
'''


def _blocks_by_name(container):
    out = {}
    for block in container.blocks:
        if block.name:
            out[block.name] = block
    for group in container.block_groups:
        if group.name:
            out[group.name] = group
    return out


def test_nested_class_keeps_the_full_parent_chain():
    # Truncating the chain to one level yields method:Outer.run, which collides
    # with a genuine Outer.run and silently merges two distinct symbols.
    container = CodeFileParser().parse_to_blocks(
        NESTED_PY, "mod.py", "src/mod.py", "python"
    )
    run = _blocks_by_name(container)["run"]
    assert run.code_metadata.qualified_name == "method:Outer.Inner.run"


def test_parsing_is_deterministic():
    first = CodeFileParser().parse_to_blocks(NESTED_PY, "mod.py", "src/mod.py", "python")
    second = CodeFileParser().parse_to_blocks(NESTED_PY, "mod.py", "src/mod.py", "python")
    names = lambda c: [b.code_metadata.qualified_name for b in c.blocks if b.code_metadata]
    hashes = lambda c: [b.content_hash for b in c.blocks]
    assert names(first) == names(second)
    assert hashes(first) == hashes(second)


def test_only_a_top_level_container_becomes_a_group() -> None:
    # A nested class is a block like a method -- one span, addressable, with its
    # own members hung off it. Groups never nest.
    container = CodeFileParser().parse_to_blocks(NESTED_PY, "mod.py", "src/mod.py", "python")
    groups = {g.name: g for g in container.block_groups}
    assert set(groups) == {"Outer"}
    assert groups["Outer"].parent_index is None

    inner = _blocks_by_name(container)["Inner"]
    assert inner.code_metadata.kind == "class"
    assert inner.parent_index == groups["Outer"].index
    assert inner.parent_block_index is None


def test_a_nested_definition_hangs_off_the_block_enclosing_it() -> None:
    container = CodeFileParser().parse_to_blocks(NESTED_PY, "mod.py", "src/mod.py", "python")
    by_name = _blocks_by_name(container)
    run, inner = by_name["run"], by_name["Inner"]
    # The two parent fields are exclusive: a block naming a group as parent must
    # appear in that group's children, and run() sits inside Inner's bytes, so
    # listing it under Outer would stop Outer's children from tiling it.
    assert run.parent_block_index == inner.index
    assert run.parent_index is None
    assert run.code_metadata.qualified_name == "method:Outer.Inner.run"


def test_a_function_nested_in_a_function_is_a_block_of_its_own() -> None:
    src = b"def outer():\n    def inner():\n        return 1\n    return inner()\n"
    container = CodeFileParser().parse_to_blocks(src, "m.py", "src/m.py", "python")
    by_name = _blocks_by_name(container)
    assert container.block_groups == []
    assert by_name["inner"].parent_block_index == by_name["outer"].index
    assert by_name["inner"].code_metadata.qualified_name == "function:outer.inner"


def test_an_empty_class_is_still_a_group() -> None:
    # Nothing to tile, but it stays a group so members added later have a home
    # and the record keeps one node per top-level type.
    container = CodeFileParser().parse_to_blocks(
        b"class Foo:\n    pass\n", "m.py", "src/m.py", "python"
    )
    assert [g.name for g in container.block_groups] == ["Foo"]


def test_local_variables_are_not_class_fields():
    src = b'''
class A:
    LIMIT = 5
    def go(self):
        local = 1
        return local
'''
    container = CodeFileParser().parse_to_blocks(src, "a.py", "src/a.py", "python")
    kinds = {b.name: b.code_metadata.kind for b in container.blocks if b.code_metadata}
    assert kinds.get("LIMIT") == "field"
    assert "local" not in kinds


def test_imports_get_their_own_block():
    src = b"from .helpers import parse\nimport os\n"
    container = CodeFileParser().parse_to_blocks(src, "a.py", "src/a.py", "python")

    imports = next(b for b in container.blocks
                   if b.code_metadata and b.code_metadata.kind == "imports")
    # Import statements are real content and must survive as block text; the
    # run of them coalesces into one block rather than one block per statement.
    assert imports.data["text"] == src.decode()

    relations = {(e["relation"], e["toName"]) for e in imports.code_metadata.pending_edges}
    assert ("IMPORTS_FROM", ".helpers") in relations
    assert ("IMPORTS_FROM", "os") in relations
    assert ("IMPORTS", "parse") in relations
    # The innermost block containing the statement owns the edge, so these are
    # sourced from the imports block rather than from the file record.
    assert all(e["fromKind"] == "block" for e in imports.code_metadata.pending_edges)


def test_unknown_language_returns_empty_container():
    container = CodeFileParser().parse_to_blocks(b"x = 1", "q.hcl", "infra/q.hcl", None)  # no config
    assert container.blocks == []
    assert container.block_groups == []


def test_broken_syntax_still_yields_symbols():
    src = b"def ok():\n    return 1\n\ndef broken(:\n"
    parsed = parse_code(src, "python")
    assert any(s.name == "ok" for s in parsed.symbols)
    assert parsed.parse_error_line is not None


@pytest.mark.asyncio
async def test_iparser_contract():
    parser = CodeFileParser()
    result = await parser.parse(
        b"def go():\n    pass\n", "a.py", {"file_path": "src/a.py", "language": "python"}
    )
    assert result.block_container.blocks
    assert result.metadata["language"] == "python"
    assert "py" in parser.supported_formats()


def test_docstring_extraction_with_annotated_signature():
    """Annotations with colons must not prevent docstring extraction."""
    src = b'def process(data: dict[str, Any], count: int = 0) -> list[str]:\n    """Transform data into strings."""\n    return []\n'
    container = CodeFileParser().parse_to_blocks(src, "m.py", "src/m.py", "python")
    func = next(b for b in container.blocks if b.name == "process")
    assert func.code_metadata.docstring == "Transform data into strings."


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(b"# \x93price\x94 \x80 5\n", "# “price” € 5\n", id="windows-1252"),
        pytest.param("# Zoë €\n".encode(), "# Zoë €\n", id="utf-8"),
    ],
)
def test_decode_source_reads_windows_1252(raw: bytes, expected: str) -> None:
    assert decode_source(raw) == expected.encode("utf-8")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("# -*- coding: koi8-r -*-\ns = 'Привет'\n".encode("koi8-r"),
                     "# -*- coding: koi8-r -*-\ns = 'Привет'\n", id="koi8-r"),
        pytest.param("#!/usr/bin/env python\n# vim: set fileencoding=latin-1 :\n# \x81\n".encode("latin-1"),
                     "#!/usr/bin/env python\n# vim: set fileencoding=latin-1 :\n# \x81\n", id="latin-1-line-2"),
        pytest.param("# coding: no-such-codec\n# café\n".encode("cp1252"), "# coding: no-such-codec\n# café\n",
                     id="unknown-codec"),
        pytest.param("\n\n# coding: koi8-r\n# ж\n".encode("koi8-r"), "\n\n# coding: koi8-r\n# Ö\n",
                     id="cookie-past-line-2"),
    ],
)
def test_decode_source_honours_a_pep_263_coding_declaration(raw: bytes, expected: str) -> None:
    """A file that is not UTF-8 is read in the encoding its first two lines declare (PEP 263); a cookie further
    down, or a codec Python does not know, leaves the Windows-1252 fallback."""
    assert decode_source(raw).decode("utf-8") == expected


@pytest.mark.parametrize("codec", ["base64", "rot13", "undefined", "unicode_escape", "utf-16", "utf-7", "zlib"])
def test_a_cookie_naming_a_codec_no_source_is_in_is_ignored(codec: str) -> None:
    """Binary transforms raise and escape codecs rewrite the text (`\\n` becoming a newline moves every line):
    such a declaration leaves the Windows-1252 fallback, and decoding never raises."""
    raw = f"# -*- coding: {codec} -*-\ns = 'a\\nb'  # caf\xe9\n".encode("latin-1")
    assert decode_source(raw).decode("utf-8") == f"# -*- coding: {codec} -*-\ns = 'a\\nb'  # café\n"


def test_a_cookie_on_line_2_counts_only_under_a_comment_or_blank_line_1() -> None:
    raw = "x = 1\n# coding: koi8-r\n# ж\n".encode("koi8-r")
    assert decode_source(raw).decode("utf-8") == "x = 1\n# coding: koi8-r\n# Ö\n"


def test_text_that_is_not_source_ignores_a_coding_line() -> None:
    """A Markdown heading such as "# Video transcoding: base64 notes" is no declaration: decode_text without
    ``source_code`` neither applies it nor raises."""
    raw = "# Video transcoding: base64 notes\ncaf\xe9\n".encode("latin-1")
    assert decode_text(raw) == "# Video transcoding: base64 notes\ncafé\n"
    koi = "# coding: koi8-r\n# ж\n".encode("koi8-r")
    assert decode_text(koi) == "# coding: koi8-r\n# Ö\n"
    assert decode_text(koi, source_code=True) == "# coding: koi8-r\n# ж\n"


def test_a_declared_encoding_keeps_block_text_and_offsets() -> None:
    raw = "# -*- coding: koi8-r -*-\ndef привет():\n    return 'мир'\n\ndef other():\n    return 1\n".encode("koi8-r")
    container = CodeFileParser().parse_to_blocks(raw, "m.py", "m.py", "python")
    named = _blocks_by_name(container)
    assert named["привет"].data["text"].endswith("def привет():\n    return 'мир'\n\n")
    assert named["other"].data["start_line"] == 5


@pytest.mark.asyncio
async def test_parse_uses_the_extension_it_was_given_when_the_name_has_none() -> None:
    """The parsing service picks this parser by extension. A record whose name
    carries none ("build-script", declared as py) must not come back empty."""
    source = b"def main():\n    return 1\n"

    result = await CodeFileParser().parse(source, "build-script", {"extension": "py"})

    assert result.metadata["language"] == "python"
    assert result.block_container.blocks


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "extension"), [("configure", None), ("notes.txt", "txt")])
async def test_parse_keeps_the_text_of_a_file_with_no_language(name: str, extension: str | None) -> None:
    """The service sends a shell-mime file here by its mime (`sh` is a code format now); an extensionless script
    such as `configure` has no language to parse with, and its text must not come back as no block."""
    result = await CodeFileParser().parse(b"#!/bin/sh\necho hello world\n", name, {"extension": extension})

    assert "echo hello world" in "".join(b.data for b in result.block_container.blocks)


@pytest.mark.asyncio
async def test_parse_keeps_the_text_of_a_large_file_with_no_language() -> None:
    """Over the code size limit, an extensionless script is still read as text, not returned as an empty success."""
    content = b"#!/bin/sh\n" + b"echo hello world\n" * (MAX_FILE_SIZE_BYTES // 17 + 1)
    assert len(content) > MAX_FILE_SIZE_BYTES

    result = await CodeFileParser().parse(content, "configure", {"extension": None})

    assert "echo hello world" in result.block_container.blocks[-1].data


@pytest.mark.asyncio
async def test_parse_masks_cython_when_the_extension_given_is_pyx() -> None:
    """A name with no extension ("build-script", declared as pyx) is still Cython: `cpdef` is masked."""
    result = await CodeFileParser().parse(b"cpdef int run(int x):\n    return x\n", "build-script", {"extension": "pyx"})

    assert "run" in _blocks_by_name(result.block_container)


@pytest.mark.asyncio
async def test_parse_prefers_the_file_name_over_the_extension_it_was_given() -> None:
    result = await CodeFileParser().parse(b"x = 1\n", "main.py", {"extension": "go"})

    assert result.metadata["language"] == "python"


def test_calls_attach_to_the_enclosing_symbol() -> None:
    container = CodeFileParser().parse_to_blocks(NESTED_PY, "mod.py", "src/mod.py", "python")
    run = _blocks_by_name(container)["run"]
    assert [e["toName"] for e in run.code_metadata.pending_edges] == ["helper"]


def test_python_keeps_builtin_named_calls_on_untyped_receivers() -> None:
    """`payload.get()` may be a dict's or a repo object's (`qs.get()`, `cache.get()`);
    the builder decides from the receiver's type and never guesses these by name."""
    src = b'''
def go(payload, label):
    payload.get("k")
    label.lower()
    return custom(payload)
'''
    container = CodeFileParser().parse_to_blocks(src, "a.py", "src/a.py", "python")
    go = _blocks_by_name(container)["go"]
    assert [e["toName"] for e in go.code_metadata.pending_edges] == ["get", "lower", "custom"]


def test_typed_receiver_keeps_a_builtin_named_method() -> None:
    # `client.get()` where client is a repo type must survive: it is resolvable.
    src = b'''
def go():
    client: Client = build()
    return client.get("/health")
'''
    container = CodeFileParser().parse_to_blocks(src, "a.py", "src/a.py", "python")
    go = _blocks_by_name(container)["go"]
    get = next(e for e in go.code_metadata.pending_edges if e["toName"] == "get")
    assert get["receiverType"] == "Client"


def test_builtins_do_not_become_edges() -> None:
    src = b"def go():\n    print(len([1]))\n    return custom()\n"
    container = CodeFileParser().parse_to_blocks(src, "a.py", "src/a.py", "python")
    go = _blocks_by_name(container)["go"]
    names = [e["toName"] for e in go.code_metadata.pending_edges]
    assert names == ["custom"]


def test_typescript_heritage_and_type_table() -> None:
    src = b'''
export class Service extends Base implements Runnable {
  run(id: string) {
    const r: Repo = this.repo;
    return r.find(id);
  }
}
'''
    container = CodeFileParser().parse_to_blocks(src, "svc.ts", "src/svc.ts", "typescript")
    service = _blocks_by_name(container)["Service"]
    relations = {(e["relation"], e["toName"]) for e in service.code_metadata.pending_edges}
    assert ("INHERITS", "Base") in relations
    assert ("IMPLEMENTS", "Runnable") in relations

    run = _blocks_by_name(container)["run"]
    find = next(e for e in run.code_metadata.pending_edges if e["toName"] == "find")
    assert find["receiverType"] == "Repo"  # from `const r: Repo`


def test_typescript_field_types_resolve_member_calls() -> None:
    src = b'''
export class Controller {
  private _model: CodeActionModel;
  private readonly _list = new List();
  private _hover?: Hover | undefined;
  go() {
    this._model.trigger();
    this._list.reveal();
    this._hover?.hide();
  }
}
'''
    container = CodeFileParser().parse_to_blocks(src, "c.ts", "src/c.ts", "typescript")
    edges = {e["toName"]: e for e in _blocks_by_name(container)["go"].code_metadata.pending_edges}
    assert edges["trigger"]["receiverType"] == "CodeActionModel"  # annotated field
    assert edges["reveal"]["receiverType"] == "List"  # `= new List()`
    assert edges["hide"]["receiverType"] == "Hover"  # `Hover | undefined`


def test_pending_edges_are_not_capped() -> None:
    call_count = 600
    body = "\n".join(f"    call_{i}()" for i in range(call_count))
    src = f"def big():\n{body}\n".encode()
    container = CodeFileParser().parse_to_blocks(src, "big.py", "src/big.py", "python")
    big = _blocks_by_name(container)["big"]
    targets = {e["toName"] for e in big.code_metadata.pending_edges}
    assert targets == {f"call_{i}" for i in range(call_count)}


def test_file_summary_keeps_every_export() -> None:
    from app.models.blocks import BlockType

    export_count = 510
    src = "\n".join(
        f"export function f{i}() {{}}" for i in range(export_count)
    ).encode()
    container = CodeFileParser().parse_to_blocks(src, "mod.js", "src/mod.js", "javascript")
    summary = next(b for b in container.blocks if b.type == BlockType.RECORD_SUMMARY)
    exported = {
        e["toName"] for e in summary.code_metadata.pending_edges
        if e["relation"] == "EXPORTS"
    }
    assert exported == {f"f{i}" for i in range(export_count)}


# -- density caps (P-4) --------------------------------------------------------


def test_a_file_past_the_block_cap_is_declined(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_file_parser, "MAX_BLOCKS_PER_FILE", 3)
    four = b"".join(b"def f%d():\n    return %d\n" % (i, i) for i in range(4))
    three = b"".join(b"def f%d():\n    return %d\n" % (i, i) for i in range(3))

    assert CodeFileParser().parse_to_blocks(four, "m.py", "m.py", "python") is None
    assert CodeFileParser().parse_to_blocks(three, "m.py", "m.py", "python") is not None


def _facts(container, name) -> list[dict]:
    return _blocks_by_name(container)[name].code_metadata.pending_edges or []


def test_repeated_calls_keep_one_fact_and_facts_per_block_are_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = "".join(f"    g{i}()\n    g{i}()\n" for i in range(10))
    source = f"def f():\n{body}".encode()

    container = CodeFileParser().parse_to_blocks(source, "m.py", "m.py", "python")
    calls = [f["toName"] for f in _facts(container, "f")]
    assert calls == [f"g{i}" for i in range(10)]
    # The first call site's line is the one kept.
    assert _facts(container, "f")[0]["line"] == 2

    monkeypatch.setattr(code_file_parser, "MAX_FACTS_PER_BLOCK", 4)
    container = CodeFileParser().parse_to_blocks(source, "m.py", "m.py", "python")
    assert [f["toName"] for f in _facts(container, "f")] == ["g0", "g1", "g2", "g3"]


def test_functions_passed_as_values_never_crowd_out_a_blocks_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_file_parser, "MAX_FACTS_PER_BLOCK", 2)
    source = b"def f():\n    consume(alpha, beta)\n    important()\n"
    facts = _facts(CodeFileParser().parse_to_blocks(source, "m.py", "m.py", "python"), "f")
    assert sorted((f["relation"], f["toName"]) for f in facts) == [
        ("CALLS", "consume"), ("CALLS", "important"), ("INDIRECT_CALL", "alpha"), ("INDIRECT_CALL", "beta")]


CYTHON_PYX = b'''cimport numpy as cnp
from libc.math cimport sqrt

ctypedef double DTYPE_t

cdef inline int _fast(int a, int b) nogil:
    return a + b

def helper(x):
    """Help."""
    return sqrt(x)

cpdef double dist(double[:] a):
    return sqrt(a[0])

cdef extern from "math.h":
    double cos(double x)

cdef class Tree(Base):
    cdef public int n
    cpdef int size(self) except -1:
        return self.n
'''


@pytest.mark.parametrize("name", ["tree.pyx", "tree.pxd"])
def test_cython_files_are_read_with_the_python_grammar(name: str) -> None:
    """scikit-learn and pandas keep core code in .pyx, behind `cimport` lines the Python grammar cannot read.
    `def`, `cdef`/`cpdef` functions and `cdef class` are definitions; the other Cython lines stay in the
    file's blocks as text."""
    container = CodeFileParser().parse_to_blocks(CYTHON_PYX, name, f"src/{name}")

    named = _blocks_by_name(container)
    assert {"helper", "_fast", "dist", "Tree", "size"} <= set(named)
    assert named["helper"].code_metadata.language == "python"
    assert named["helper"].code_metadata.docstring == "Help."
    assert named["size"].code_metadata.qualified_name == "method:Tree.size"
    assert named["dist"].data["text"].startswith("cpdef double dist(double[:] a):")
    assert "".join(b.data["text"] for b in container.blocks[:-1]) == CYTHON_PYX.decode()


def test_cython_masking_keeps_every_offset() -> None:
    masked = cython.mask(CYTHON_PYX)
    assert len(masked) == len(CYTHON_PYX)
    assert masked.count(b"\n") == CYTHON_PYX.count(b"\n")
    assert b"cimport" not in masked
    assert masked.index(b"dist(") == CYTHON_PYX.index(b"dist(")
    assert cython.mask(b"def f(x):\n    return x\n") == b"def f(x):\n    return x\n"


@pytest.mark.parametrize(
    ("source", "name"),
    [
        pytest.param(b"class A:\n    def m(self):\n        pass\n    def n(self):\n        pass\ndef f():\n    pass\n",
                     "a.py", id="python-methods"),
        pytest.param(b"class A {\n  m() {\n    return 1;\n  }\n  n() {\n    return 2;\n  }\n}\n", "a.js", id="js-methods"),
        pytest.param(b"# c\n  # indented comment\ndef f():\n    pass\n", "a.py", id="indented-gap"),
        pytest.param(b"class Demand:\n    cpu: int  # tokens\n    mem_bytes: int\n    # spare\n    gpu: int\n",
                     "a.py", id="trailing-comment"),
        pytest.param(b"from a import *  # noqa: F403\n\nx = 1\n", "a.py", id="trailing-comment-import"),
        pytest.param(b"export interface Row {\n  toolName: string;\n  label: string; // shown\n  done: boolean;\n}\n",
                     "a.ts", id="ts-semicolons"),
        pytest.param(b"  export enum C {\n    A = 1,\n    B = 2,\n  }\n  \n  export enum D {\n    X = 1,\n  }\n",
                     "a.ts", id="ts-trailing-comma"),
    ],
)
def test_a_block_ends_on_its_own_last_line_not_the_next_definitions_first(source: bytes, name: str) -> None:
    """A member's span ran to the next member's first byte, past that line's indentation, so its endLine was the
    next definition's start line and its text ended with the indentation."""
    container = CodeFileParser().parse_to_blocks(source, name, name)
    spans = [b for b in container.blocks if b.data.get("start_line")]
    for block in spans:
        assert block.data["text"].endswith("\n"), (block.name, block.data["text"])
        assert block.data["end_line"] - block.data["start_line"] + 1 == block.data["text"].count("\n")
    for before, after in zip(spans, spans[1:]):
        if before.parent_index == after.parent_index and before.parent_block_index == after.parent_block_index:
            assert before.data["end_line"] < after.data["start_line"], (before.name, after.name)


def _cython_names(source: bytes) -> set[str]:
    container = CodeFileParser().parse_to_blocks(source, "m.pyx", "m.pyx")
    return {name for name in _blocks_by_name(container) if name}


def test_a_bracket_in_a_cython_string_or_comment_does_not_swallow_the_file() -> None:
    source = b'cdef str OPEN = "("\ncdef str CLOSE = \')\'  # :(\nx = 1  # :(\n\ndef f():\n    return 1\n\ncdef class C:\n    def g(self):\n        return 2\n'
    assert {"f", "C", "g"} <= _cython_names(source)


@pytest.mark.parametrize(("source", "names"), [
    pytest.param(b"cdef int[:] f(int[:] a):\n    return a\n", {"f"}, id="memoryview-return"),
    pytest.param(b"cdef np.ndarray[double, ndim=2] g(x):\n    return x\n", {"g"}, id="ndarray-return"),
    pytest.param(b"cdef inline int h(int x): return x\n\ndef k():\n    return h(1)\n", {"h", "k"}, id="one-line-body"),
    pytest.param(b"cdef void a(int n) nogil:\n    pass\ncdef int b(int n) except *:\n    return n\n"
                 b"cdef int c(int n) noexcept nogil:\n    return n\n", {"a", "b", "c"}, id="suffixes"),
    pytest.param(b"cdef int f(int a,\n          int b) except -1:\n    return a\n", {"f"}, id="multi-line-header"),
    pytest.param(b"cdef public class A [object AObj, type AType]:\n    def m(self):\n        pass\n", {"A", "m"},
                 id="public-class-c-names"),
])
def test_cython_function_and_class_headers_are_definitions(source: bytes, names: set[str]) -> None:
    assert names <= _cython_names(source)


def test_a_python_file_is_never_masked_as_cython() -> None:
    """`cdef` is a plain identifier in Python: a broken .py keeps its `cdef(...)` call as upstream reads it."""
    source = b"cdef = load()\ncdef(3)\n\ndef broken(:\n    pass\n"
    py = CodeFileParser().parse_to_blocks(source, "m.py", "m.py")
    calls = {f["toName"] for b in py.blocks for f in (b.code_metadata.pending_edges or []) if f.get("toName")}
    assert {"load", "cdef"} <= calls
    assert [s.text for s in parse_code(source, "python").symbols] == [
        s.text for s in parse_code(source, "python", cython_source=False).symbols]
    assert cython.mask(source) != source  # what the .pyx path would have changed


@pytest.mark.parametrize(("source", "names"), [
    pytest.param(b"def a():\n    return 1\n\ndef f(ndarray[object] arr, object key not None, const char* s, int n=3):\n"
                 b"    return arr\n\ndef b():\n    return 2\n", {"a", "f", "b"}, id="typed-parameters"),
    pytest.param(b"def f(int n):\n    cdef int i\n    for i from 0 <= i < n:\n        g(i)\n\ndef h():\n    pass\n",
                 {"f", "h"}, id="for-from"),
    pytest.param(b'IF UNAME_SYSNAME == "Windows":\n    def win():\n        pass\nELIF X:\n    pass\nELSE:\n'
                 b"    def other():\n        pass\n", {"win", "other"}, id="compile-time-if"),
    pytest.param(b"cdef class E:\n    property public_id:\n        def __get__(self):\n            return 1\n"
                 b"    def m(self):\n        return <object>self.x if <int>self.y else c'*'\n\ndef after(x):\n"
                 b"    return f(&x)\n", {"E", "public_id", "m", "after"}, id="property-casts-char-address"),
    pytest.param(b"cdef public class T(B) [\n    object TObj, type TType ]:\n    def m(self):\n        pass\n",
                 {"T", "m"}, id="multi-line-c-names"),
])
def test_cython_constructs_the_python_grammar_cannot_read_are_masked(source: bytes, names: set[str]) -> None:
    container = CodeFileParser().parse_to_blocks(source, "m.pyx", "m.pyx")
    assert names <= {name for name in _blocks_by_name(container) if name}
    assert "parse_error_line" not in container.blocks[-1].data


def test_a_cython_file_with_no_definitions_is_read_as_lines() -> None:
    """A .pxd of declarations only is no single giant block: it is tiled in line spans like a file with no grammar."""
    source = b"".join(b"cdef extern from \"h%d.h\":\n    int f%d(int x)\n\n" % (i, i) for i in range(100))
    container = CodeFileParser().parse_to_blocks(source, "decls.pxd", "decls.pxd")
    spans = container.blocks[:-1]
    assert len(spans) > 1 and max(b.data["end_line"] - b.data["start_line"] + 1 for b in spans) <= 80
    assert "".join(b.data["text"] for b in spans) == source.decode()


def test_a_cython_file_read_as_lines_keeps_its_imports_and_calls() -> None:
    parsed = parse_code(b"import os\n\nos.getcwd()\n", "python", cython_source=True)
    assert all(s.name is None for s in parsed.symbols)
    assert {"os", "getcwd"} <= {f.to_name for f in parsed.pending}


def test_an_escaped_newline_keeps_a_cython_string_open() -> None:
    source = b'cdef int n\ns = "foo\\\ncdef NOT_A_DECL"\ndef f(): pass\n'
    assert cython.mask(source)[11:] == source[11:]


def test_a_one_line_cython_class_is_a_class() -> None:
    source = b"cdef class Foo(Base): pass\ncdef class Bar: pass\n"
    assert [(s.kind, s.name) for s in parse_code(source, "python", cython_source=True).symbols if s.name] == [
        ("class", "Foo"), ("class", "Bar")]


def test_cython_cast_masking_is_linear_in_the_statement() -> None:
    """Each cast looks back only at the bytes before it, never at the whole statement so far: four times the casts
    take about four times as long, where the quadratic scan took sixteen."""
    def statement(pairs: int) -> bytes:
        return b"x = (" + b" and ".join([b"b <double>a", b"(<double>a)"] * pairs) + b")\n"

    def fastest(source: bytes) -> float:
        took = []
        for _ in range(3):
            with thread_cpu() as cpu:       # CPU time: a busy host's waiting is not the masking's work
                cython.mask(source)
            took.append(cpu.seconds)
        return min(took)

    small, large = statement(1000), statement(4000)
    assert fastest(large) < 8 * fastest(small)
    masked = cython.mask(large)
    assert masked.count(b"<double>") == 4000 and len(masked) == len(large)


def test_code_between_block_comments_is_not_a_trailing_comment() -> None:
    source = b"void f() {} /*a*/ int x = compute(); /*b*/\nvoid g() {}\n"
    assert "compute" in {f.to_name for f in parse_code(source, "cpp").pending}
    # `/*/ x */` is still one comment: the `/*/` that opens it is no `*/`.
    assert [s.text for s in parse_code(b"void f() {} /*/ x */\nvoid g() {}\n", "cpp").symbols] == [
        "void f() {} /*/ x */\n", "void g() {}\n"]


@pytest.mark.parametrize("comment", [b"//", b"#"])
def test_a_php_line_comment_ends_at_a_closing_tag(comment: bytes) -> None:
    """`?>` ends a PHP line comment, so `compute()` after it is code and keeps its call fact."""
    source = b"<?php\nfunction a() {} " + comment + b" note ?><?= compute() ?><?php\nfunction b() {}\n"
    parsed = parse_code(source, "php")
    assert any(p.to_name == "compute" for p in parsed.pending)


def test_a_rust_attribute_after_a_definition_is_not_a_trailing_comment() -> None:
    """`#` opens a comment in Python or Ruby, not in Rust (`#[inline]`) or C (`#define`)."""
    source = b"fn a() {} #[inline] fn b() {\n    work();\n}\n"
    b = next(s for s in parse_code(source, "rust").symbols if s.name == "b")
    assert b.text.startswith("#[inline] fn b() {") or b.text.startswith("fn b() {")


def test_a_cython_file_still_broken_after_masking_has_no_facts() -> None:
    """Facts read from a tree the mask could not repair are noise (a parameter name read as a call)."""
    parsed = parse_code(b"x = compute(1)\ny = ) (\n", "python", cython_source=True)
    assert parsed.symbols and all(s.name is None for s in parsed.symbols)
    assert parsed.pending == []
    assert parsed.parse_error_line == 2


def test_a_backslash_continued_cython_statement_is_masked_whole() -> None:
    source = (b'cdef extern from "x.h" \\\n    namespace "y" nogil:\n    cdef cppclass K:\n'
              b"        K(int handler)\n\ndef f():\n    return 1\n")
    masked = cython.mask(source)
    assert masked.split(b"\n")[:4] == [b" " * len(line) for line in source.split(b"\n")[:4]]
    parsed = parse_code(source, "python", cython_source=True)
    assert [s.name for s in parsed.symbols if s.name] == ["f"] and parsed.parse_error_line is None


def test_a_backslash_continued_cython_header_is_a_definition() -> None:
    source = (b"cdef public api object \\\n        wrap(const shared_ptr[CBuf]& buf, base):\n"
              b"    cdef Buf result = Buf.__new__(Buf)\n    return result\n\n"
              b"cdef public class \\\n        Holder(Base):\n    def m(self):\n        pass\n")
    masked = cython.mask(source)
    assert len(masked) == len(source) and masked.count(b"\n") == source.count(b"\n")
    parsed = parse_code(source, "python", cython_source=True)
    assert [(s.kind, s.name) for s in parsed.symbols if s.name] == [
        ("function", "wrap"), ("class", "Holder"), ("method", "m")]
    assert parsed.parse_error_line is None


def test_a_cython_class_continued_right_after_cdef_keeps_its_class() -> None:
    source = b"cdef\\\n class C:\n    def f(self): pass\n"
    masked = cython.mask(source)
    assert len(masked) == len(source) and masked.count(b"\n") == source.count(b"\n")
    assert [(s.kind, s.name) for s in parse_code(source, "python", cython_source=True).symbols if s.name] == [
        ("class", "C"), ("method", "f")]


def test_a_ruby_empty_regex_after_a_definition_keeps_its_call() -> None:
    """`//` opens a comment in C-family languages, not in Ruby, where it is an empty regex."""
    source = b"def a; end; //.match(s)\ndef b\n  work()\nend\n"
    assert "match" in {f.to_name for f in parse_code(source, "ruby").pending}


@pytest.mark.parametrize(("source", "names"), [
    pytest.param("cdef class Café:\n    def m(self):\n        pass\n".encode(), {"Café", "m"}, id="class"),
    pytest.param("cdef int café(int n, ñame not None):\n    return n\n\ndef m():\n    pass\n".encode(),
                 {"café", "m"}, id="function"),
])
def test_cython_headers_with_utf8_names_are_definitions(source: bytes, names: set[str]) -> None:
    assert len(cython.mask(source)) == len(source)
    assert names <= {s.name for s in parse_code(source, "python", cython_source=True).symbols if s.name}


def test_a_long_cython_parameter_type_is_read_in_linear_time() -> None:
    """Four times the type bytes take about four times as long, where retrying at every byte took sixteen."""
    def header(size: int) -> bytes:
        return b"def f(" + b"A" * size + b" x):\n    return x\n"

    def fastest(source: bytes) -> float:
        took = []
        for _ in range(3):
            started = time.perf_counter()
            cython.mask(source)
            took.append(time.perf_counter() - started)
        return min(took)

    small, large = header(4000), header(16000)
    assert fastest(large) < 8 * fastest(small)
    assert cython.mask(large).endswith(b" x):\n    return x\n") and cython.mask(large)[6:16006].strip() == b""


def test_a_multiline_string_stays_inside_its_cython_declaration() -> None:
    source = b'cdef str s = """\ndef ghost():\n    pass\n"""\ndef real(): pass\n'
    masked = cython.mask(source)
    assert len(masked) == len(source) and masked.count(b"\n") == source.count(b"\n")
    assert {s.name for s in parse_code(source, "python", cython_source=True).symbols if s.name} == {"real"}


async def test_source_the_grammar_cannot_get_through_in_time_is_left_to_the_text_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """``None`` is what makes the pipeline index a file as text; and the event loop keeps turning meanwhile."""
    monkeypatch.setattr(engine, "MAX_GRAMMAR_SECONDS", 0.2, raising=False)
    source = b"/* a\n" * 4_000
    turns = 0

    async def count_turns() -> None:
        nonlocal turns
        while True:
            await asyncio.sleep(0.01)
            turns += 1

    counting = asyncio.create_task(count_turns())
    try:
        assert await CodeFileParser().parse_to_blocks_off_loop(source, "a.js") is None
    finally:
        counting.cancel()
    assert turns >= 3
    assert parse_code(source, "javascript").skipped_reason == "too_slow"


def test_reading_in_pieces_keeps_every_byte_of_a_file_longer_than_one() -> None:
    source = "".join(f"def f{i}():\n    return 'é{i}'\n\n" for i in range(600)).encode()
    parsed = parse_code(source, "python")
    assert parsed.parse_error_line is None
    assert [s.name for s in parsed.symbols if s.kind == "function"] == [f"f{i}" for i in range(600)]
    assert b"".join(source[s.start_byte:s.end_byte] for s in parsed.symbols) == source


@pytest.mark.parametrize("limit", ["MAX_GRAMMAR_SECONDS", "MAX_BLOCKS_PER_FILE"])
async def test_the_parsing_service_gets_a_declined_files_own_lines(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    """It has no other reader to turn to: an empty answer would mark the file empty."""
    monkeypatch.setattr(engine if limit == "MAX_GRAMMAR_SECONDS" else code_file_parser, limit, -1 if limit == "MAX_GRAMMAR_SECONDS" else 1)
    source = "# ![x](https://pictures.example/a.png)\ndef a(): pass\n\ndef b(): pass\n"
    result = await CodeFileParser().parse(source.encode(), "a.py")
    assert result.metadata["skipped"] is True
    assert "\n".join(b.data for b in result.block_container.blocks) == source.rstrip("\n")
    assert not any(b.code_metadata for b in result.block_container.blocks)
