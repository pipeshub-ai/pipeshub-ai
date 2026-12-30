"""The symbols tier (T3): a language with a config and no call types gets named symbols, an outline and `read_code` by
symbol, and nothing else (CG11 Q2, CG32).

A language slice adds a row to OUTLINE_CASES: a file, the exact named symbols it declares, and a construct the grammar
gets wrong with the definitions that must survive above it. `symbols_jsonl` gives those symbols in the notation of a
CG14 case's `symbols.jsonl` ({"path", "qualified", "lang"}), so the same rows seed the accuracy case.
"""
import pytest

from app.agents.actions.code_graph.ops import SYMBOLS_ONLY_LANGUAGES, coverage_for
from app.models.blocks import BlockType
from app.modules.parsers.code_parser import CodeFileParser, detect_language
from app.modules.parsers.code_parser.lang_config import LANGUAGES

# What CG14's endpoint reads as no symbol (EE tests/evals/code_graph/pipeline.py): unnamed kinds, line-keyed spans.
_UNNAMED_KINDS = frozenset({"imports", "header", "statements", "file_summary", "comment", "filler"})

# (file name, source, named symbols as "kind:Qualified", source with a bad construct, symbols that must survive it)
OUTLINE_CASES = [
    ("lib/repo.dart",
     b"import 'dart:io';\n\n/// A repo.\nclass Repo extends Base {\n  int id = 0;\n\n  /// Saves it.\n"
     b"  void save() { print(id); }\n}\n\nenum Mode { a, b }\n\nint top(int a) => a;\n",
     {"class:Repo", "method:Repo.save", "enum:Mode", "function:top"},
     b"class Repo {\n  void save() {}\n}\n\nint top(int a) => a;\n\nvoid broken( {\n",
     {"class:Repo", "method:Repo.save", "function:top"}),
]


def _parse(path: str, src: bytes):  # noqa: ANN202 - a BlocksContainer or None
    name = path.rsplit("/", 1)[-1]
    return CodeFileParser().parse_to_blocks(src, name, path, detect_language(name))


def _items(container) -> list:
    return [*container.blocks, *container.block_groups]


def symbols_jsonl(path: str, src: bytes) -> list[dict]:
    """The named symbols of one file, as CG14 `symbols.jsonl` rows."""
    rows = []
    for item in _items(_parse(path, src)):
        meta = item.code_metadata
        kind, _, tail = (meta.qualified_name or "").partition(":") if meta else ("", "", "")
        if tail and kind not in _UNNAMED_KINDS and not (tail[:1] == "L" and tail[1:2].isdigit()) and tail != "anonymous":
            rows.append({"path": path, "qualified": meta.qualified_name, "lang": meta.language})
    return rows


def _reconstruct(container) -> bytes:
    """Top-level spans in source order (as test_exhaustiveness.reconstruct)."""
    items = [(b.code_metadata.start_line, b.index, b.data["text"]) for b in container.blocks
             if b.type is BlockType.CODE and b.parent_index is None and b.parent_block_index is None]
    items += [(g.code_metadata.start_line, g.index, g.data["text"]) for g in container.block_groups
              if g.parent_index is None]
    return "".join(text for *_, text in sorted(items)).encode()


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
    assert _reconstruct(container) == src
    assert not [item.code_metadata.pending_edges for item in _items(container)
                if item.code_metadata and item.code_metadata.pending_edges]


@pytest.mark.parametrize(("path", "src", "expected", "bad", "survives"), OUTLINE_CASES, ids=_IDS)
def test_a_bad_construct_keeps_the_definitions_above_it(path, src, expected, bad, survives) -> None:
    assert survives <= {r["qualified"] for r in symbols_jsonl(path, bad)}
    assert _reconstruct(_parse(path, bad)) == bad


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
