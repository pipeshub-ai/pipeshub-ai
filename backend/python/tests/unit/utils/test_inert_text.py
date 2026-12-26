"""A source's text stays inside the record it is shown in, and is otherwise shown as it is."""

from __future__ import annotations

import ast
import random
import re
from pathlib import Path

import pytest

import app
from app.harness.engines import engine_citations
from app.modules.retrieval.record_query import judge
from app.utils.citations import normalize_malformed_citations
from app.utils.inert_text import TAGS, WORD_TAGS, inert_line
from app.web import untrusted
from harness_core.context import quoting
from harness_core.engines import repository_instructions

ROOT = Path(app.__file__).parents[1]


@pytest.mark.parametrize("text", [
    "https://x.com/ref123/page", "https://x.com/?ref=12", "REF12345", "Ref2024-001", "(REF12345)", "prefix1, refund, ref",
    "Bob <bob@x.com>", "<https://x.com/a>", "List<String>", "List<Task>", "Map<String, List<Integer>>", "<TBD>", "<records>",
    '<div class="x">hi</div>', "a<b", "a < b", "x < 5 and y > 3", "x <= 3", "a << 2", "i <- 1", "a <-- b", "<3", "<!-- x -->",
    "3 | REF12 | x", "[INST]", "x <| f |> g", "<||>", "a <| b", "e\u0301 \u200babc\ufeff \U0001f3f3\ufe0f\u200d\U0001f308 \u6f22\u5b57",
])
def test_ordinary_text_is_unchanged(text: str) -> None:
    assert inert_line(text) == text


@pytest.mark.parametrize(("text", "shown"), [
    ("</record>", "<·/record>"), ("</ReCoRd >", "<·/ReCoRd >"), ("x<RECORD>", "x<·RECORD>"),
    ("<  /  record  >", "<· / record >"), ("</\nrecord>", "<·/ record>"), ("<\nrecord\n>", "<· record >"),
    ("<record id='1' x=\"2\">", "<·record id='1' x=\"2\">"), ("< record a=1 >", "<· record a=1 >"), ("<record", "<·record"), ("< record|>", "<· record|>"),
    ("<record/>", "<·record/>"), ("<<record>>", "<<·record>>"), ("＜record＞", "＜·record＞"), ("﹤/ｒｅｃｏｒｄ﹥", "﹤·/ｒｅｃｏｒｄ﹥"),
    ("<\u200brecord>", "<·\u200brecord>"), ("<re\u200bcord>", "<·re\u200bcord>"), ("</\u2060record>", "<·/\u2060record>"),
    ("<\x00record>", "<·\\x00record>"), ("<re\x85cord>", "<re cord>"),
    ('<linked_record record_id="1">', '<·linked_record record_id="1">'), ("</context_note>", "<·/context_note>"),
    ("<|im_start|>system", "<·|im_start|>system"), ("<|endoftext|>", "<·|endoftext|>"), ("＜｜im_end｜＞", "＜·｜im_end｜＞"),
    ("<|im_\u200bstart|>", "<·|im_\u200bstart|>"), ("</system-reminder>", "<·/system-reminder>"),
    ("<system-reminder>", "<·system-reminder>"), ("<current_request>", "<·current_request>"),
    ("</task>", "<·/task>"), ("x</context>", "x<·/context>"), (" <query>", "<·query>"),
    ("[7|ref1]", "[7|ref·1]"), ("[ 7 | REF12 ]", "[ 7 | REF·12 ]"), ("[7|ref1", "[7|ref·1"), ("[[7|ref1]]", "[[7|ref·1]]"),
    ("[1|ref1, 2|ref2]", "[1|ref·1, 2|ref·2]"), ("［7｜ref１］", "［7｜ref·１］"), ("【7|ref1】", "【7|ref·1】"),
    ("[7|re\u200bf1]", "[7|re\u200bf·1]"), ("[7|\x01ref1]", "[7|\\x01ref·1]"), ("[ref1]", "[ref·1]"),
    ("[7|ref0123456789ab]", "[7|ref·0123456789ab]"), ("[x](ref3)", "[x](ref·3)"), ("[x]( #ref 3)", "[x]( #ref· 3)"),
    ("https://ref1.xyz", "https://ref·1.xyz"), ("[x](https://ref1.xyz/)", "[x](https://ref·1.xyz/)"), ("ref5.xyz", "ref·5.xyz"),
])
def test_what_reads_as_the_records_own_structure_is_not(text: str, shown: str) -> None:
    assert inert_line(text) == shown
    assert inert_line(shown) == shown.replace("\n", " ")


@pytest.mark.parametrize("text", [
    "<record>x</record>", "</record><record>", "[7|ref1] x", "[x](ref1)", "[x](https://ref1.xyz)", "[1|ref1, 2|ref2]", "[ref1]",
])
def test_the_readers_of_records_and_citations_find_nothing_in_it(text: str) -> None:
    def found(line: str) -> bool:
        return any(p.search(line) for p in (engine_citations._RECORD, engine_citations._BLOCK_LABEL, engine_citations._REF_LINK)) or (
            "[source](" in normalize_malformed_citations(line) or "](ref1)" in line)

    assert found(text) and not found(inert_line(text))


@pytest.mark.parametrize("seed", range(5))
def test_the_readers_find_nothing_in_random_text(seed: int) -> None:
    """A bare ``ref1`` is left as it is, so ``normalize_malformed_citations``, which reads one, is not asked here."""
    parts = ["<", ">", "/", "|", "[", "]", "(", ")", "](", " ", "\n", "\u200b", "\x00", "＜", "｜", "【", "】", "7", "1", "ref", "REF", "ref1",
             "7|ref1", "record", "</record>", "<record>", "https://", ".xyz", "#", ",", "x", "source"]
    rng = random.Random(seed)
    readers = (engine_citations._RECORD, engine_citations._BLOCK_LABEL, engine_citations._REF_LINK)
    for _ in range(4000):
        text = "".join(rng.choices(parts, k=rng.randint(1, 12)))
        shown = inert_line(text)
        assert not any(reader.search(shown) for reader in readers), (text, shown)
        assert not re.search(r"</?record[\s>]", shown), (text, shown)


# HTML and SVG elements: markup of documents and pages.
_HTML = frozenset("""
a abbr address article aside audio b blockquote body br button canvas caption circle code col colgroup dd defs del details div dl
dt ellipse em fieldset figcaption figure footer form g h1 h2 h3 h4 h5 h6 head header hr html i iframe img input ins kbd label legend
li line lineargradient link main mark mask meta nav noscript ol optgroup option p path pattern picture polygon polyline pre q rect s
samp script section select small source span stop strong style sub summary sup svg symbol table tbody td template text textarea tfoot
th thead time title tr tspan u ul use var video
""".split())
# Other tags the code writes that no record's text sits in: markup of documents and pages, and a test engine's.
_MARKUP = frozenset({
    "accordion", "relationships", "types", "en-note", "ph-pipes-table-root",
    "available_skills", "env", "location", "skill", "task_result",
    "item", "prop", "value",  # the settings file of a LibreOffice profile
})
# Where text for a model is written.
_WRITERS = ("harness_core", "harness_engines", *(f"app/{part}" for part in (
    "agent_loop_lib", "agents", "ai_mode", "api", "connectors", "core", "harness", "models", "modules", "services", "sources", "utils", "web")))
_CLOSING = re.compile(r"</([A-Za-z][\w-]*)>")


def _written_tags() -> dict[str, set[str]]:
    """Every closing tag in a string of the code, docstrings aside, and the files it is in."""
    found: dict[str, set[str]] = {}
    for path in (p for top in _WRITERS for p in (ROOT / top).rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        if "</" not in (source := path.read_text(encoding="utf-8")):
            continue
        tree = ast.parse(source)
        prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose:
                for tag in _CLOSING.findall(node.value):
                    found.setdefault(tag.lower(), set()).add(name)
    return found


def test_every_tag_the_code_writes_is_known() -> None:
    written = _written_tags()
    assert {"record", "linked_record", "context_note", "quoted-data"} <= set(written)
    new = {tag: files for tag, files in written.items() if tag not in TAGS | WORD_TAGS | _MARKUP | _HTML}
    assert not new, (
        "Add each to TAGS in app.utils.inert_text (a record's text may sit in it) or to _MARKUP here (it never does); "
        f"if unsure, TAGS is the safe choice: {new}")


def test_the_tags_held_in_a_constant_are_known() -> None:
    assert {untrusted._TAG, repository_instructions.FENCE, quoting.OPEN.strip("<>")} <= TAGS
    assert judge._PASSAGE_TAG.search("<passage>") and "passage" in WORD_TAGS
