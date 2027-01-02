"""The symbols tier (T3): a language with a config and no call types gets named symbols, an outline and `read_code` by
symbol, and nothing else.

A language slice adds a row to OUTLINE_CASES: a file, the exact named symbols it declares, and a construct the grammar
gets wrong with the definitions that must survive above it. `symbols_jsonl` gives those symbols in the notation of a
an accuracy case's `symbols.jsonl` ({"path", "qualified", "lang"}), so the same rows seed the accuracy case.
"""
import json
import os
import re
from pathlib import Path

import pytest

from app.agents.actions.code_graph.ops import SYMBOLS_ONLY_LANGUAGES, coverage_for
from app.models.blocks import BlockType
from app.modules.parsers.code_parser import CodeFileParser, detect_language
from app.modules.parsers.code_parser.engine import parse_code
from app.modules.parsers.code_parser.lang_config import LANGUAGES

# What the accuracy eval reads as no symbol: unnamed kinds, line-keyed spans.
_UNNAMED_KINDS = frozenset({"imports", "header", "statements", "file_summary", "comment", "filler"})
# A definition with no name (OCaml's `let () = ...`) is keyed by its scope and a hash of its text
# (`qualified_name_for`).
_UNNAMED_TAIL = re.compile(r"[\w.]*@[0-9a-f]{8}")

# (file name, source, named symbols as "kind:Qualified", source with a bad construct, symbols that must survive it)
OUTLINE_CASES = [
    ("lib/repo.dart",
     b"import 'dart:io';\n\n/// A repo.\nclass Repo extends Base {\n  int id = 0;\n\n  /// Saves it.\n"
     b"  void save() { print(id); }\n}\n\nenum Mode { a, b }\n\nint top(int a) => a;\n",
     {"class:Repo", "method:Repo.save", "enum:Mode", "function:top"},
     b"class Repo {\n  void save() {}\n}\n\nint top(int a) => a;\n\nvoid broken( {\n",
     {"class:Repo", "method:Repo.save", "function:top"}),
    ("scripts/deploy.sh",
     b"#!/usr/bin/env bash\n# Builds it.\nbuild() {\n  echo building\n}\n\nfunction deploy {\n  build\n"
     b"  inner() { echo nested; }\n  inner\n}\n\nfunction clean() { rm -rf out; }\ndeploy \"$@\"\n",
     {"function:build", "function:deploy", "function:deploy.inner", "function:clean"},
     # An unterminated `case` or `$(( ))` turns the whole file into one ERROR (no symbols at all); an open `if` does not.
     b"build() { echo; }\nfunction deploy { build; }\nif [ -n \"$x\" ]; then\n  echo\n",
     {"function:build", "function:deploy"}),
    ("db/schema.sql",
     b"-- Shop.\nCREATE TABLE customers (\n  id INT PRIMARY KEY,\n  name TEXT\n);\n\n"
     b"CREATE VIEW recent AS SELECT * FROM customers WHERE id > 10;\n\n"
     b"CREATE FUNCTION n_customers() RETURNS INT AS $$ SELECT count(*) FROM customers $$ LANGUAGE sql;\n\n"
     b"CREATE INDEX by_name ON customers (name);\nINSERT INTO customers VALUES (1, 'a');\n",
     {"struct:customers", "struct:recent", "function:n_customers"},
     b"CREATE TABLE a (id INT);\nCREATE VIEW v AS SELECT * FROM a;\nCREATE TABLE broken (id INT,, ;\n",
     {"struct:a", "struct:v"}),
    ("lib/shapes.ml",
     b"(* Shapes. *)\nopen Printf\n\ntype shape = Circle of float | Square of float\n\nmodule Geometry = struct\n"
     b"  let pi = 3.14159\n  let area = function\n    | Circle r -> pi *. r *. r\n    | Square s -> s *. s\nend\n\n"
     b"let rec sum = function [] -> 0. | x :: rest -> x +. sum rest\n\nlet () = printf \"%f\\n\" (sum [])\n",
     {"type_alias:shape", "module:Geometry", "function:Geometry.pi", "function:Geometry.area", "function:sum"},
     b"let f x = x\nmodule M = struct let g = 1 end\nlet h = (\n",
     {"function:f", "module:M", "function:M.g"}),
    ("lib/shapes.mli",
     b"type shape\nval describe : shape -> unit\nmodule Geometry : sig\n  val area : shape -> float\nend\n",
     {"type_alias:shape", "function:describe", "module:Geometry", "function:Geometry.area"},
     b"val f : int -> int\nmodule M : sig val g : int end\nval h : -> \n",
     {"function:f", "module:M", "function:M.g"}),
    ("lib/Shop/Cart.pm",
     b"package Shop::Cart;\nuse strict;\nuse List::Util qw(sum);\n\n# Makes a cart.\nsub new {\n"
     b"    my ($class) = @_;\n    return bless { items => [] }, $class;\n}\n\nsub total {\n"
     b"    my ($self) = @_;\n    return sum(@{ $self->{items} });\n}\n\n1;\n",
     {"module:Shop::Cart", "function:new", "function:total"},
     b"package P;\nsub a { 1 }\nsub b { 2 }\nsub c { my $x = ; \n",
     {"module:P", "function:a", "function:b"}),
    ("src/shop.adb",
     b"with Ada.Text_IO; use Ada.Text_IO;\n\npackage body Shop is\n\n   function Add (A, B : Integer) return Integer is\n"
     b"   begin\n      return A + B;\n   end Add;\n\n   function Twice (X : Integer) return Integer is (2 * X);\n"
     b"   procedure Nothing is null;\n\n   procedure Report (Total : Integer) is\n"
     b"      procedure Line is\n      begin\n         Put_Line (\"---\");\n      end Line;\n   begin\n      Line;\n"
     b"   end Report;\n\nend Shop;\n",
     {"module:Shop", "function:Shop.Add", "function:Shop.Twice", "function:Shop.Nothing", "function:Shop.Report",
      "function:Shop.Report.Line"},
     b"package body Shop is\n   procedure A is\n   begin\n      null;\n   end A;\n   function B return Integer is\n"
     b"   begin\n      return ;\n   end B;\nend Shop;\n",
     {"module:Shop", "function:Shop.A"}),
    # A spec's declarations have no body node under `package_declaration`, so they are named top-level.
    ("src/shop.ads",
     b"package Shop is\n   type Money is range 0 .. 1_000;\n   function Add (A, B : Integer) return Integer;\n"
     b"   procedure Report (Total : Integer);\nend Shop;\n",
     {"type_alias:Money", "function:Add", "function:Report"},
     b"package Shop is\n   procedure A;\n   function B return Integer;\n   type T is range ;\nend Shop;\n",
     {"function:A", "function:B"}),
]


def _parse(path: str, src: bytes):  # noqa: ANN202 - a BlocksContainer or None
    name = path.rsplit("/", 1)[-1]
    return CodeFileParser().parse_to_blocks(src, name, path, detect_language(name))


def _items(container) -> list:
    return [*container.blocks, *container.block_groups]


def symbols_jsonl(path: str, src: bytes) -> list[dict]:
    """The named symbols of one file, as accuracy-case `symbols.jsonl` rows."""
    rows = []
    for item in _items(_parse(path, src)):
        meta = item.code_metadata
        kind, _, tail = (meta.qualified_name or "").partition(":") if meta else ("", "", "")
        if tail and kind not in _UNNAMED_KINDS and not (tail[:1] == "L" and tail[1:2].isdigit()) and tail != "anonymous" \
                and not _UNNAMED_TAIL.fullmatch(tail):
            rows.append({"path": path, "qualified": meta.qualified_name, "lang": meta.language})
    return rows


def _reconstruct(container, src: bytes) -> bytes:
    """Top-level spans in source order (as test_exhaustiveness.reconstruct).

    Blocks and groups are numbered apart, so of the spans starting on one line (a statement, then a definition whose
    doc comment trails it) the next one is the one the source continues with; every byte is still used once."""
    items = [(b.code_metadata.start_line, b.data["text"].encode()) for b in container.blocks
             if b.type is BlockType.CODE and b.parent_index is None and b.parent_block_index is None]
    items += [(g.code_metadata.start_line, g.data["text"].encode()) for g in container.block_groups
              if g.parent_index is None]
    items.sort(key=lambda item: item[0])
    out = b""
    while items:
        same = [item for item in items if item[0] == items[0][0]]
        item = next((i for i in same if src.startswith(i[1], len(out))), same[0])
        items.remove(item)
        out += item[1]
    return out


_IDS = [case[0] for case in OUTLINE_CASES]


@pytest.mark.parametrize(("path", "src", "expected", "bad", "survives"), OUTLINE_CASES, ids=_IDS)
def test_named_symbols_are_exactly_the_declared_ones(path, src, expected, bad, survives) -> None:
    """Recall and precision: a config that names junk blocks fails as surely as one that misses a definition."""
    rows = symbols_jsonl(path, src)
    qualified = [r["qualified"] for r in rows]
    assert set(qualified) == expected
    assert len(qualified) == len(set(qualified)), "one symbol per name in a scope (no clause-per-block split)"
    assert {r["lang"] for r in rows} == {detect_language(path)}


@pytest.mark.parametrize(("path", "src", "expected", "bad", "survives"), OUTLINE_CASES, ids=_IDS)
def test_spans_tile_the_file_and_no_edge_facts_are_emitted(path, src, expected, bad, survives) -> None:
    container = _parse(path, src)
    assert _reconstruct(container, src) == src
    assert not [item.code_metadata.pending_edges for item in _items(container)
                if item.code_metadata and item.code_metadata.pending_edges]


@pytest.mark.parametrize(("path", "src", "expected", "bad", "survives"), OUTLINE_CASES, ids=_IDS)
def test_a_bad_construct_keeps_the_definitions_above_it(path, src, expected, bad, survives) -> None:
    assert survives <= {r["qualified"] for r in symbols_jsonl(path, bad)}
    assert _reconstruct(_parse(path, bad), bad) == bad


def test_every_symbols_only_language_has_a_case_and_names_no_edge_handler() -> None:
    """The tier is read from the config: a language added with no call types must bring its harness row, and a
    handler it names would emit facts the coverage note says it lacks."""
    assert {detect_language(case[0]) for case in OUTLINE_CASES} == SYMBOLS_ONLY_LANGUAGES
    for language in SYMBOLS_ONLY_LANGUAGES:
        cfg = LANGUAGES[language]
        assert not (cfg.import_handler_name or cfg.heritage_handler_name or cfg.type_table_handler_name), language


@pytest.mark.parametrize("language", sorted(SYMBOLS_ONLY_LANGUAGES))
def test_the_coverage_note_says_symbols_and_outline_only(language) -> None:
    gap = coverage_for([{"language": language}, {"language": "python"}])
    assert gap["languages"] == [language] and gap["cross_file_edges"] is False
    assert f"For {language}: symbols and outline only; no call, import or inheritance edges." in gap["note"]
    assert "only containment is indexed" not in gap["note"]


def test_a_language_without_a_config_keeps_the_containment_note() -> None:
    """Line-span languages (no config) have no named symbols, so the symbols sentence would be false for them."""
    note = coverage_for([{"language": "protobuf"}])["note"]
    assert "No CALLS, IMPORTS or heritage edges are extracted for protobuf; only containment is indexed." in note
    assert "symbols and outline only" not in note


# Golden files: one own file per symbols-only language, with every named symbol recorded in `symbols.jsonl`, in
# the accuracy eval's notation, so a config change that renames, drops or adds a symbol shows as a diff.
# Regenerate after a reviewed change with OUTLINE_GOLDEN_UPDATE=1.
GOLDEN_DIR = Path(__file__).with_name("fixtures") / "outline"
GOLDEN_KEY = GOLDEN_DIR / "symbols.jsonl"
GOLDEN_FILES = sorted(p.name for p in GOLDEN_DIR.iterdir() if p.name != GOLDEN_KEY.name)


def test_the_golden_files_name_exactly_their_recorded_symbols() -> None:
    found = [row for name in GOLDEN_FILES for row in symbols_jsonl(name, (GOLDEN_DIR / name).read_bytes())]
    if os.environ.get("OUTLINE_GOLDEN_UPDATE"):
        GOLDEN_KEY.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in found))
    assert found == [json.loads(line) for line in GOLDEN_KEY.read_text().splitlines()]


@pytest.mark.parametrize("name", GOLDEN_FILES)
def test_a_golden_file_tiles_and_emits_no_facts(name: str) -> None:
    src = (GOLDEN_DIR / name).read_bytes()
    container = _parse(name, src)
    assert _reconstruct(container, src) == src
    assert not [item for item in _items(container) if item.code_metadata and item.code_metadata.pending_edges]


# The golden files of the languages that have import statements (Bash's `source` is a command, SQL has none).
@pytest.mark.parametrize("name", ["Cart.pm", "geometry.ml", "geometry.mli", "shop.adb", "shop.ads"])
def test_a_golden_files_imports_are_an_imports_block(name: str) -> None:
    """`open`, `use`, `with`: grouped as the file's imports (no facts), not left as loose statements."""
    container = _parse(name, (GOLDEN_DIR / name).read_bytes())
    assert [i for i in _items(container) if i.code_metadata and (i.code_metadata.qualified_name or "").startswith("imports:")]


def test_every_symbols_only_language_has_a_golden_file() -> None:
    # Dart came before the golden files.
    assert SYMBOLS_ONLY_LANGUAGES - {detect_language(name) for name in GOLDEN_FILES} == {"dart"}


def test_a_large_sql_dump_parses_within_the_grammar_limit() -> None:
    """A dump of generated INSERTs is the big SQL file a repository holds: it parses as code (not `too_slow`) and keeps
    its table, rather than costing the whole grammar budget."""
    src = b"CREATE TABLE t (id INT, name TEXT);\n" + b"".join(
        b"INSERT INTO t VALUES (%d, 'name number %d');\n" % (i, i) for i in range(45_000))
    assert len(src) > 2 * 1024 * 1024
    parsed = parse_code(src, "sql")
    assert parsed.skipped_reason is None
    assert [s.name for s in parsed.symbols if s.name] == ["t"]


def test_a_trailing_comment_that_opens_the_next_definition_still_tiles() -> None:
    """A group and a block can start on one line (a trailing comment that becomes the next definition's doc, or two
    statements on a line): the check must follow the source, not the numbering (found on postgres's create_view.sql)."""
    src = (b"CREATE TABLE a (id INT);\n\nALTER TABLE a DROP CONSTRAINT a_pkey;  -- fails\n\nCREATE VIEW v AS SELECT * FROM a;\n"
           b"CREATE TABLE b (id INT); ALTER TABLE b ADD n INT;\n")
    container = _parse("db/views.sql", src)
    assert _reconstruct(container, src) == src
    assert {r["qualified"] for r in symbols_jsonl("db/views.sql", src)} == {"struct:a", "struct:v", "struct:b"}


# A hand-written PostgreSQL migration: the grammar reads everything between `BEGIN;` and `COMMIT;` as
# one `transaction` node, which hid every definition.
_MIGRATION = (
    b"-- Migration 0007.\nBEGIN;\n\nCREATE TABLE customers (\n    id BIGSERIAL PRIMARY KEY,\n    email TEXT NOT NULL\n);\n\n"
    b"CREATE TABLE orders (\n    id BIGSERIAL PRIMARY KEY,\n    customer_id BIGINT NOT NULL REFERENCES customers(id),\n"
    b"    total_cents INTEGER NOT NULL DEFAULT 0\n);\n\nCREATE INDEX orders_customer_idx ON orders (customer_id);\n\n"
    b"CREATE FUNCTION order_total(p_order BIGINT) RETURNS INTEGER AS $$\n"
    b"    SELECT COALESCE(SUM(total_cents), 0) FROM orders WHERE id = p_order;\n$$ LANGUAGE sql STABLE;\n\n"
    b"CREATE OR REPLACE FUNCTION touch_customer() RETURNS trigger AS $$\nBEGIN\n    NEW.created_at := now();\n"
    b"    RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\n\n"
    b"CREATE VIEW open_orders AS\n    SELECT o.id, o.total_cents FROM orders o;\n\n"
    b"CREATE MATERIALIZED VIEW revenue_by_customer AS\n    SELECT customer_id, SUM(total_cents) AS cents FROM orders"
    b" GROUP BY customer_id;\n\nCOMMIT;\n"
)


@pytest.mark.parametrize("begin,end", [(b"BEGIN;", b"COMMIT;"), (b"BEGIN WORK;", b"COMMIT WORK;"), (b"BEGIN;", b"END;")])
def test_a_migration_wrapped_in_a_transaction_keeps_its_symbols(begin: bytes, end: bytes) -> None:
    src = _MIGRATION.replace(b"BEGIN;\n\n", begin + b"\n\n", 1).replace(b"COMMIT;\n", end + b"\n")
    container = _parse("db/0007_orders.sql", src)
    assert _reconstruct(container, src) == src
    assert {r["qualified"] for r in symbols_jsonl("db/0007_orders.sql", src)} == {
        "struct:customers", "struct:orders", "function:order_total", "function:touch_customer",
        "struct:open_orders", "struct:revenue_by_customer"}


def test_a_plpgsql_function_body_is_one_function() -> None:
    """The `$$ BEGIN .. END; $$` body is the function's text: its `BEGIN`/`END` neither split it nor hide what follows."""
    src = (b"CREATE FUNCTION bump(n INT) RETURNS INT LANGUAGE plpgsql AS $$\nBEGIN\n  IF n > 0 THEN\n    RETURN n + 1;\n"
           b"  END IF;\n  RETURN 0;\nEND;\n$$;\n\nCREATE TABLE after_it (id INT);\n")
    container = _parse("db/bump.sql", src)
    assert _reconstruct(container, src) == src
    rows = {r["qualified"] for r in symbols_jsonl("db/bump.sql", src)}
    assert rows == {"function:bump", "struct:after_it"}
    bump = next(i for i in _items(container) if i.code_metadata and i.code_metadata.qualified_name == "function:bump")
    assert bump.code_metadata.start_line == 1 and 8 <= bump.code_metadata.end_line < 10  # `$$;` on 8, the table on 10


def test_shell_functions_defined_inside_if_and_case_branches_are_named() -> None:
    src = (b"if [ -n \"$ZSH_VERSION\" ]; then\n  f() { echo 1; }\nelif false; then\n  g() { echo 2; }\nelse\n"
           b"  h() { echo 3; }\nfi\ncase \"$OS\" in\n  linux) k() { :; } ;;\nesac\ntop() { :; }\n")
    assert _reconstruct(_parse("env.sh", src), src) == src
    assert {r["qualified"] for r in symbols_jsonl("env.sh", src)} == {
        "function:f", "function:g", "function:h", "function:k", "function:top"}


def test_the_subs_of_a_block_form_perl_package_are_named() -> None:
    src = b"package Foo {\n  sub new { 1 }\n}\npackage Bar;\nsub old { 2 }\n1;\n"
    assert _reconstruct(_parse("lib/Foo.pm", src), src) == src
    assert {r["qualified"] for r in symbols_jsonl("lib/Foo.pm", src)} == {
        "module:Foo", "function:Foo.new", "module:Bar", "function:old"}


@pytest.mark.parametrize(("path", "src", "expected"), [
    ("lib/ops.ml", b"let (+) x y = x - y\nlet f x = x\n", {"function:(+)", "function:f"}),
    ("lib/ops.mli", b"val (+) : int -> int -> int\nval f : int\n", {"function:(+)", "function:f"}),
    ("lib/Init.pm", b"BEGIN { sub f { 1 } }\nsub top { 3 }\n", {"function:f", "function:top"}),
    ("lib/Cond.pm", b"if (1) { sub f { 1 } } elsif (2) { sub g { 2 } } else { sub h { 3 } }\nunless (0) { sub u { 4 } }\n"
     b"sub top { 5 }\n", {"function:f", "function:g", "function:h", "function:u", "function:top"}),
    ("src/shop-reset.adb", b"separate (Shop)\nprocedure Reset is\nbegin\n   null;\nend Reset;\n", {"function:Reset"}),
    ("src/swap.ads", b"generic\n   type T is private;\n   with function Compare (A, B : T) return Boolean;\n"
     b"procedure Swap (A, B : in out T);\n", {"function:Swap"}),
    ("src/foo.ads", b"generic\n   type T is private;\n   with procedure P;\npackage Foo is\n   procedure F;\nend Foo;\n",
     {"function:F"}),
], ids=["ocaml-operator", "ocaml-interface-operator", "perl-begin-block", "perl-conditional-branches", "ada-separate-body",
    "ada-generic-subprogram", "ada-generic-package"])
def test_operators_phase_blocks_and_generics_are_named(path, src, expected) -> None:
    """Formal parameters of a generic (`with function Compare`, `with procedure P`) stay unnamed."""
    assert _reconstruct(_parse(path, src), src) == src
    assert {r["qualified"] for r in symbols_jsonl(path, src)} == expected
