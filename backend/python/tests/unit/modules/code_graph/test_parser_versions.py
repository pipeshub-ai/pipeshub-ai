"""Per-language parser versions (CG11): a changed language gets a new version, and only its blocks go stale.

Each language's fingerprint (its config, engine.py and the whole modules its handlers live in, as parsed code, so
comments and formatting do not count) is pinned in ``parser_versions.json`` with its version, and PARSER_VERSION as
``_global``. After changing how a language parses, bump it in
``version.LANGUAGE_PARSER_VERSIONS`` (or PARSER_VERSION for an engine-wide change), then re-pin with
``PARSER_VERSIONS_UPDATE=1 pytest tests/unit/modules/code_graph/test_parser_versions.py`` and review the diff.
The update re-pins only languages whose version moved: a changed fingerprint at an unchanged version still
fails, and a change that really parses nothing differently is re-pinned by hand in the JSON.
"""
import ast
import dataclasses
import hashlib
import inspect
import json
import os
from pathlib import Path

import pytest

from app.modules.code_graph import symbol_index, version
from app.modules.code_graph.version import (
    LANGUAGE_PARSER_VERSIONS,
    PARSER_VERSION,
    parse_version,
    parser_version_for,
)
from app.modules.parsers.code_parser import bindings, engine, languages
from app.modules.parsers.code_parser.lang_config import LANGUAGES
from app.modules.parsers.code_parser.languages import cython

PINS = Path(__file__).with_name("parser_versions.json")
_BINDING_LANGUAGES = ("java", "c", "cpp", "python")


def _canon(value: object) -> str:
    # A frozenset's or dict's repr follows hash order, which differs per process.
    if isinstance(value, frozenset):
        return repr(sorted(value))
    if isinstance(value, dict):
        return repr(sorted(value.items()))
    return repr(value)


def _handler_modules(name: str) -> set:
    cfg = LANGUAGES[name]
    found = {engine._IMPORT_HANDLERS.get(cfg.import_handler_name),
             engine._HERITAGE_HANDLERS.get(cfg.heritage_handler_name),
             engine._TYPE_TABLE_HANDLERS.get(cfg.type_table_handler_name),
             languages.MACRO_TABLE_HANDLERS.get(cfg.macro_table_handler_name)}
    found |= {table.get(name) for table in (languages.CALLEE_HANDLERS, languages.MACRO_ARGUMENT_HANDLERS,
                                            languages.RECEIVER_TYPE_HANDLERS, languages.MODIFIER_HANDLERS,
                                            languages.BODY_HANDLERS)}
    # The whole module, not the function: a handler's helpers and constants change its output too.
    modules = {engine} | {inspect.getmodule(fn) for fn in found if fn is not None}
    modules |= {bindings} if name in _BINDING_LANGUAGES else set()  # mark_bindings runs after their parse (CG13)
    return modules | ({cython} if name == "python" else set())


def _code_dump(source: str) -> str:
    """The module as parsed code without docstrings: a docstring edit parses nothing differently."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and body \
                and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            node.body = body[1:] or [ast.Pass()]
    return ast.dump(tree)


def test_a_docstring_edit_leaves_the_code_dump_unchanged() -> None:
    src = '"""m"""\nclass A:\n    """old"""\n    x = 1\n\n    def f(self):\n        """old"""\n        return 1\n'
    assert _code_dump(src) == _code_dump(src.replace("old", "new").replace('"""m"""', '"""module"""'))


def test_a_code_edit_in_a_first_statement_changes_the_code_dump() -> None:
    """Only a string-constant statement is a docstring: a first statement that is code still counts."""
    assert _code_dump("def f():\n    g(1)\n    return 1\n") != _code_dump("def f():\n    g(2)\n    return 1\n")
    assert _code_dump("x = 1\n") != _code_dump("x = 2\n")


def fingerprint(name: str) -> str:
    cfg = LANGUAGES[name]
    parts = [repr(sorted((f.name, _canon(getattr(cfg, f.name))) for f in dataclasses.fields(cfg)))]
    parts.append(repr(engine._FUNCTION_SCOPES.get(cfg.type_table_handler_name)))   # data in `languages`, not code
    parts += [_code_dump(inspect.getsource(m)) for m in sorted(_handler_modules(name), key=lambda m: m.__name__)]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def _current() -> dict[str, list[str] | str]:
    return {"_global": PARSER_VERSION} | {name: [parser_version_for(name), fingerprint(name)] for name in sorted(LANGUAGES)}


def test_a_changed_language_has_a_new_version() -> None:
    current = _current()
    pinned = json.loads(PINS.read_text())
    if pinned.get("_global") != PARSER_VERSION:
        # A global bump dated on or before a live language bump would leave that language's old blocks current.
        unmoved = sorted(n for n in LANGUAGES if n in pinned and pinned[n][0] == current[n][0])
        assert not unmoved, (f"PARSER_VERSION moved but {unmoved} did not: date the global bump after every live "
                             "LANGUAGE_PARSER_VERSIONS entry")
    if os.environ.get("PARSER_VERSIONS_UPDATE"):
        pinned = {"_global": PARSER_VERSION} | {
            name: (now if name not in pinned or pinned[name][0] != now[0] else pinned[name])
            for name, now in current.items() if name != "_global"}
        PINS.write_text(json.dumps(pinned, indent=1, sort_keys=True) + "\n")
    unbumped = sorted(n for n in LANGUAGES if n in pinned and pinned[n][0] == current[n][0] and pinned[n][1] != current[n][1])
    assert not unbumped, (f"{unbumped} parse differently at the same version: bump them in "
                          "LANGUAGE_PARSER_VERSIONS (or PARSER_VERSION), then re-pin (see this file's docstring)")
    assert current == pinned, "re-pin parser_versions.json (see this file's docstring)"


def test_every_language_version_is_a_date_of_three_integers() -> None:
    # `2026.12.24+ruby` would read as (2026, 12, 24) in symbol_index and still fail here.
    for name, own in LANGUAGE_PARSER_VERSIONS.items():
        assert name in LANGUAGES, f"{name!r} is no lang_config language, so its bump would apply to nothing"
        assert len(own.split(".")) == 3 and all(p.isdigit() for p in own.split(".")), own
        assert symbol_index._version(own) == parse_version(own)
    for name in LANGUAGES:
        assert parse_version(parser_version_for(name)) >= parse_version(PARSER_VERSION)
    outgrown = sorted(n for n, own in LANGUAGE_PARSER_VERSIONS.items() if parse_version(own) <= parse_version(PARSER_VERSION))
    assert not outgrown, f"{outgrown} no longer differ from PARSER_VERSION: delete them from LANGUAGE_PARSER_VERSIONS"


@pytest.mark.parametrize("value", ["2026.12", "2026.12.24.1", "2026.12.x"])
def test_a_version_is_exactly_three_integers(value: str) -> None:
    with pytest.raises(ValueError):
        parse_version(value)


def test_a_language_bump_changes_that_language_only(monkeypatch: pytest.MonkeyPatch) -> None:
    before = {name: parser_version_for(name) for name in LANGUAGES}
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", "2099.01.01")
    after = {name: parser_version_for(name) for name in LANGUAGES}
    assert after.pop("lua") == "2099.01.01"
    before.pop("lua")
    assert after == before
    assert parser_version_for(None) == parser_version_for("objc") == PARSER_VERSION


def test_a_bump_older_than_the_global_version_is_outgrown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", "2026.01.01")
    assert parser_version_for("lua") == PARSER_VERSION
    monkeypatch.setattr(version, "PARSER_VERSION", "2099.01.01")
    assert parser_version_for("ruby") == "2099.01.01", "a global bump re-stamps a bumped language too"


def test_blocks_and_blobs_carry_their_languages_version() -> None:
    from app.modules.parsers.code_parser.code_file_parser import parse_code_to_blocks

    for name, source in (("ruby", b"class A < B\nend\n"), ("python", b"def f():\n    pass\n")):
        container = parse_code_to_blocks(source, f"x.{'rb' if name == 'ruby' else 'py'}", "x", name)
        assert container.code_facts_version == parser_version_for(name)


@pytest.mark.asyncio
async def test_each_block_node_is_stamped_with_its_languages_version(graph, index_file) -> None:
    await index_file("rb", "app/a.rb", b"class A < B\n  def run; end\nend\n", "ruby")
    await index_file("py", "app/b.py", b"class C:\n    def run(self):\n        pass\n", "python")
    stamps = {(doc["language"], doc["parserVersion"]) for doc in graph.blocks.values() if doc.get("language")}
    assert stamps == {("ruby", parser_version_for("ruby")), ("python", parser_version_for("python"))}


def test_a_block_is_stamped_by_its_stored_language(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.models.blocks import Block, BlockType, CodeMetadata, DataFormat
    from app.modules.code_graph.block_projection import (
        BlockProjectionContext,
        serialize_block_for_graph,
    )

    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", "2099.01.01")
    ctx = BlockProjectionContext(org_id="o", record_id="r", record_group_id="g", connector_id="c",
                                 file_path="a.lua", language="lua")
    for meta, stamp in ((None, PARSER_VERSION), (CodeMetadata(language="dart"), PARSER_VERSION),
                        (CodeMetadata(language="lua"), "2099.01.01")):
        block = Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="x", code_metadata=meta)
        doc = serialize_block_for_graph(block, ctx, block_id="b", is_block_group=False, parent_block_id=None)
        assert doc["parserVersion"] == parser_version_for(doc["language"]) == stamp, meta
