"""Small files made to cost far more than their size: they are read in time and memory that follow the size."""

from __future__ import annotations

import io
import json
import random
import re
import tracemalloc
import zipfile
from typing import TYPE_CHECKING

import pytest

from app.modules.parsers.code_parser import engine
from app.modules.parsers.code_parser.engine import parse_code
from app.modules.parsers.encryption import raise_if_odf_encrypted
from app.modules.parsers.json.json_parser import _loads_allowing_comments
from app.modules.parsers.markdown.mdx_parser import MDXParser
from app.modules.parsers.ooxml.main_part import as_plain_package
from app.modules.parsers.yaml.structural_yaml_parser import StructuralYAMLParser
from app.modules.parsers.yaml.template_dialect import (
    _ANY_TAG,
    _BARE_TAG_POSITION,
    _GO_MARKERS,
    DIALECTS,
    TagScan,
    TemplateDialect,
    detect_template_dialect,
)
from app.modules.parsers.yaml.yaml_parser import YAMLParser
from app.services.parsing.interface import ParseError, UnreadableFileError
from tests.support.cpu_budget import CpuReading, thread_cpu

if TYPE_CHECKING:
    from collections.abc import Callable

_SECONDS = 3.0  # of CPU; each case below takes milliseconds, the patterns they replace took far longer than this


def _in_time(work: Callable[[], object]) -> object:
    spent = CpuReading()
    try:
        with thread_cpu() as spent:
            return work()
    finally:
        assert spent.seconds < _SECONDS


# ----- code


def test_a_chain_of_calls_that_is_no_simple_value_is_refused_at_once() -> None:
    chain = "a" + "()" + ".b()" * 24 + "[0].c"
    assert _in_time(lambda: engine._PY_SIMPLE_EXPR.fullmatch(chain)) is None
    _in_time(lambda: parse_code(f"def f():\n    return {chain}\n".encode(), "python"))


def test_the_simple_values_are_the_same_as_before() -> None:
    before = re.compile(r"[A-Za-z_][\w.]*(\(.*\))?(\.[A-Za-z_]\w*(\(.*\))?)*", re.S)
    rng = random.Random(7)
    for _ in range(20_000):
        text = "".join(rng.choice("ab1_.().()[ \n") for _ in range(rng.randint(1, 11)))
        assert bool(engine._PY_SIMPLE_EXPR.fullmatch(text)) == bool(before.fullmatch(text)), repr(text)


# ----- zip members


def _lying_zip(member: str, others: dict[str, bytes], megabytes: int, method: int = zipfile.ZIP_DEFLATED) -> bytes:
    """A zip whose *member* inflates to *megabytes* and declares 100 bytes."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        for name, data in others.items():
            archive.writestr(name, data)
        archive.writestr(member, b"\0" * (megabytes * 1024 * 1024))
    raw = bytearray(out.getvalue())
    size = (megabytes * 1024 * 1024).to_bytes(4, "little")
    at = raw.find(size)
    while at >= 0:
        raw[at : at + 4] = (100).to_bytes(4, "little")
        at = raw.find(size, at + 4)
    return bytes(raw)


def _peak(work: Callable[[], object]) -> int:
    tracemalloc.start()
    try:
        work()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("method", [zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA], ids=["deflate", "bzip2", "lzma"])
def test_an_odf_manifest_that_inflates_past_its_declared_size_is_not_read_whole(method: int) -> None:
    content = _lying_zip("META-INF/manifest.xml", {}, 64, method)
    assert _peak(lambda: raise_if_odf_encrypted(content)) < 8 * 1024 * 1024


def test_a_template_member_that_inflates_past_its_declared_size_is_refused() -> None:
    ns = "http://schemas.openxmlformats.org/package/2006"
    main = "application/vnd.ms-word.document.macroEnabled.main+xml"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{ns}/content-types"><Override PartName="/word/document.xml" ContentType="{main}"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{ns}/relationships"><Relationship Id="r" Type="{office}" Target="word/document.xml"/></Relationships>',
        "word/document.xml": "<w/>",
    }
    fine = {name: text.encode() for name, text in parts.items()}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in fine.items():
            archive.writestr(name, data)
    assert as_plain_package(out.getvalue(), "word", label="DOCM")
    content = _lying_zip("word/media/image1.png", fine, 64)

    def refused() -> None:
        with pytest.raises(UnreadableFileError):
            as_plain_package(content, "word", label="DOCM")

    assert _peak(refused) < 8 * 1024 * 1024


# ----- JSON


@pytest.mark.parametrize("text", ["{" + "/* " * 60_000, '{"' + '\\"' * 60_000, "[" + '"\\"' * 60_000, "{" + "/*/" * 60_000])
def test_openers_that_are_never_closed_are_still_not_json(text: str) -> None:
    def load() -> None:
        with pytest.raises(json.JSONDecodeError):
            _loads_allowing_comments(text)

    _in_time(load)


@pytest.mark.parametrize("text", ["{} /* open", "[1] /*/", '{"a": 1} "open'])
def test_what_an_unclosed_token_hides_is_not_accepted(text: str) -> None:
    with pytest.raises(json.JSONDecodeError):
        _loads_allowing_comments(text)


# ----- MDX


def _old_mdx(content: str) -> str:
    """The conversion as the patterns made it (with a tag name that is not cut short to find a closing tag)."""
    allowed = {"CodeGroup", "Info", "AccordionGroup", "Accordion"}

    def block(match: re.Match[str]) -> str:
        tag, inner = match.group("tag"), match.group("content").strip()
        if tag not in allowed:
            return ""
        return {"Info": f"\n\n> **Note:**\n>\n> {inner}\n", "Accordion": inner}.get(tag, f"\n\n{inner}\n")

    title = r"<Accordion\s+title=['\"](.+?)['\"]\s*>(.*?)</Accordion>"
    content = re.sub(title, lambda m: f"\n\n### {m[1]}\n\n{m[2].strip()}\n", content, flags=re.S)
    tag = r"<(?P<tag>[A-Za-z][A-Za-z0-9]*)(?![A-Za-z0-9])[^>]*>(?P<content>.*?)</(?P=tag)>"
    content = re.sub(tag, block, content, flags=re.S)
    content = re.sub(r"<[A-Za-z][A-Za-z0-9]*[^>]*/>", "", content, flags=re.S)
    content = re.sub(r"</[A-Za-z][A-Za-z0-9]*>", "", content)
    return re.sub(r"\n\s*\n", "\n\n", content).strip()


def test_mdx_is_converted_as_before() -> None:
    rng = random.Random(11)
    pieces = ["<Info>", "</Info>", "<Accordion title=\"T\">", "<Accordion title='a\" b'>", "</Accordion>", "<b>", "</b>", "<b/>",
              "<Card x='1' />", "<Info", ">", "/>", "x", " ", "\n", "\n\n", "<CodeGroup>", "</CodeGroup>", "\"", "<", "</"]  # fmt: skip
    parser = MDXParser(None)
    for _ in range(20_000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 12)))
        assert parser.convert_mdx_to_md(text.encode()).decode() == _old_mdx(text), repr(text)


@pytest.mark.parametrize(
    "text",
    [
        "<a>" * 60_000,
        "<a" * 60_000 + ">",
        "".join(f"<a{n}>" for n in range(40_000)),
        '<Accordion title="x">' * 20_000,
        '<Accordion title="' * 20_000,
        "<a <b " * 30_000 + "/ >",
    ],
    ids=["unclosed", "unfinished", "distinct", "accordions", "titles", "self-closing"],
)
def test_mdx_tags_that_are_never_closed_cost_no_more_than_their_size(text: str) -> None:
    _in_time(lambda: MDXParser(None).convert_mdx_to_md(text.encode()))


# ----- YAML


def test_aliases_of_aliases_are_refused_before_they_are_expanded() -> None:
    rows = ["a0: &a0 [x, x, x, x, x, x, x, x, x]"]
    rows += [f"a{n}: &a{n} [{', '.join([f'*a{n - 1}'] * 9)}]" for n in range(1, 10)]
    with pytest.raises(ParseError, match="aliases"):
        _in_time(lambda: YAMLParser._load_documents("\n".join(rows)))


def test_a_long_chain_of_doubling_aliases_is_refused() -> None:
    rows = ["a0: &a0 [x]"] + [f"a{n}: &a{n} [*a{n - 1}, *a{n - 1}]" for n in range(1, 2000)]
    with pytest.raises(ParseError, match="aliases"):
        _in_time(lambda: YAMLParser._load_documents("\n".join(rows)))


def test_the_documents_of_one_file_share_the_alias_budget() -> None:
    rows = ["a0: &a0 [x, x, x, x, x, x, x, x, x]"]
    rows += [f"a{n}: &a{n} [{', '.join([f'*a{n - 1}'] * 9)}]" for n in range(1, 6)]
    document = "\n".join(rows)
    assert len(YAMLParser._load_documents(document)) == 1  # within the budget by itself
    with pytest.raises(ParseError, match="aliases"):
        _in_time(lambda: YAMLParser._load_documents("\n---\n".join([document] * 50)))


def test_ordinary_anchors_in_many_documents_still_load() -> None:
    document = "base: &base {image: x, tags: [a, b]}\none: *base\ntwo: *base"
    assert len(YAMLParser._load_documents("\n---\n".join([document] * 200))) == 200


def test_merge_keys_and_long_texts_are_counted_too() -> None:
    merged = ["a0: &a0 {k: 1}"] + [f"a{n}: &a{n} {{<<: [*a{n - 1}, *a{n - 1}]}}" for n in range(1, 40)]
    with pytest.raises(ParseError, match="aliases"):
        _in_time(lambda: YAMLParser._load_documents("\n".join(merged)))
    long_text = f"a: &a {'x' * 1_000_000}\nb: [{', '.join(['*a'] * 200)}]"
    with pytest.raises(ParseError, match="aliases"):
        _in_time(lambda: YAMLParser._load_documents(long_text))


def test_an_alias_that_contains_itself_is_refused() -> None:
    with pytest.raises(ParseError, match="contains itself"):
        YAMLParser._load_documents("a: &a [*a]")


def test_ordinary_anchors_still_load() -> None:
    text = "base: &base {image: x, tags: [a, b]}\none:\n  <<: *base\n  name: one\ntwo: *base\n"
    [data] = YAMLParser._load_documents(text)
    assert data["one"] == {"image": "x", "tags": ["a", "b"], "name": "one"}
    assert data["two"] == data["base"]


def test_a_large_file_without_aliases_is_never_refused() -> None:
    assert YAMLParser._load_documents("\n".join(f"- {'x' * 700}" for _ in range(3_000)))


_OLD_TAGS = {
    TemplateDialect.GO: r"\{\{.*?\}\}",
    TemplateDialect.JINJA: r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}",
    TemplateDialect.ERB: r"<%.*?%>",
    TemplateDialect.MUSTACHE: r"\{\{\{.*?\}\}\}|\{\{.*?\}\}",
}


def test_template_tags_are_found_as_before() -> None:
    rng = random.Random(3)
    cases: list[tuple[TagScan, re.Pattern[str]]] = [(DIALECTS[d].tag, re.compile(p, re.S)) for d, p in _OLD_TAGS.items()]
    cases.append((_ANY_TAG, re.compile(r"\{\{.*?\}\}|\{%.*?%\}|<%.*?%>")))
    for _ in range(20_000):
        text = "".join(rng.choice("{{}}%%<>#a\n") for _ in range(rng.randint(2, 16)))
        for scan, pattern in cases:
            assert scan.findall(text) == pattern.findall(text), (pattern.pattern, text)
            assert scan.sub(lambda tag: "_" * len(tag), text) == pattern.sub(lambda m: "_" * len(m[0]), text)


@pytest.mark.parametrize("text", ["{{ " * 60_000, "k: {% " * 40_000, "<% " * 40_000 + "%}", ("{{ " * 300 + "\n") * 300])
def test_template_openers_that_are_never_closed_cost_no_more_than_their_size(text: str) -> None:
    _in_time(lambda: detect_template_dialect(text))
    for spec in DIALECTS.values():
        _in_time(lambda spec=spec: spec.tag.findall(text))


def test_template_positions_and_go_markers_are_recognised_as_before() -> None:
    bare = re.compile(r"^\s*(?:-\s+)*(?:[^\s\"'#{<][^:]*:\s+)?(?:\{\{|\{%|<%)")
    go = re.compile(r"\{\{-|-\}\}|\{\{\s*-?\s*(end|if|range|with|define)\b")
    rng = random.Random(5)
    for _ in range(50_000):
        line = "".join(rng.choice(["- ", "-", " ", "\t", ":", ": ", "a", '"', "#", "{", "{{", "{%", "<%"]) for _ in range(rng.randint(1, 9)))
        assert bool(_BARE_TAG_POSITION.match(line)) == bool(bare.match(line)), repr(line)
        tag = "".join(rng.choice(["{{", "}}", "-", " ", "\t", "end", "if", "x"]) for _ in range(rng.randint(1, 7)))
        assert bool(_GO_MARKERS.search(tag)) == bool(go.search(tag)), repr(tag)


@pytest.mark.parametrize(
    ("text", "dialect"),
    [
        ("a: b: c\n" + "- " * 200_000 + "x{{ a }}\n", None),
        ("a: b: c\n" + "- " * 200_000 + "x: {{ a }}\n", TemplateDialect.GO),
        ("{{#a}}\nk: {{" + " " * 100_000 + "x }}\n", TemplateDialect.MUSTACHE),
    ],
    ids=["list-markers", "list-markers-before-a-key", "blanks-in-a-tag"],
)
def test_a_long_line_costs_no_more_than_its_size_to_detect(text: str, dialect: TemplateDialect | None) -> None:
    assert _in_time(lambda: detect_template_dialect(text)) == dialect


@pytest.mark.parametrize("dialect", [None, TemplateDialect.GO])
def test_a_long_run_of_list_markers_costs_no_more_than_its_size_to_chunk(dialect: TemplateDialect | None) -> None:
    text = "a: b: c\n" + "- " * 200_000 + "x{{ a }}\n"
    parsed = _in_time(lambda: StructuralYAMLParser().parse_text(text, "markers.yaml", dialect))
    assert "".join(block.data for block in parsed.container.blocks) == text.strip("\n")
