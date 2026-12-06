"""The text route keeps a source file's lines: verbatim, in order, and numbered as an editor numbers them."""
from __future__ import annotations

import random

import pytest

from app.agents.actions.code_graph.text_lines import text_lines_of
from app.modules.parsers.text.plain_text_parser import (
    WINDOW_CHARS,
    plain_text_to_blocks,
)

# Lines as they occur in the files these types hold: `*` comment lines, markup, one-line JSON, long lines, blanks.
_IDL = """\
// Copyright 2024 The Authors.
/*
 * A comment block.
 * - not a list
 * 1. not a numbered one
 */
[Exposed=Window, ImplementedAs=Foo]
interface Bar : Baz {
  // trailing
  attribute DOMString name;   //   spaces kept

  [CallWith=Isolate] void run();
};
"""
_JSON = '{\n  "a": [1, 2, 3],\n  "b": {"c": null, "d": "e"},\n  "f": []\n}\n'
_HTML = "<!DOCTYPE html>\n<html>\n<body>\n  <div id=a class=b></div>\n  <script>\n    x();\n  </script>\n</body>\n</html>\n"
_GN = 'import("//build/config/c.gni")\n\nsource_set("a") {\n  sources = [\n    "a.cc",  # note\n  ]\n  deps = [ ":b" ]\n}\n'
_BODIES = {"idl": _IDL, "json": _JSON, "html": _HTML, "gn": _GN}


def _read_back(text: str) -> list[str]:
    found = text_lines_of({"block_containers": plain_text_to_blocks(text).model_dump(mode="json")})
    assert found is not None
    assert found.exact
    return [line for _, line in found.numbered()]


@pytest.mark.parametrize("ext", sorted(_BODIES))
def test_every_line_of_a_source_file_is_kept_verbatim_at_its_own_number(ext: str) -> None:
    text = _BODIES[ext]
    disk = text.split("\n")
    kept = _read_back(text)
    # Trailing blank lines are not stored; every line up to the last one with text is.
    assert kept == disk[: len(kept)]
    assert sum(1 for line in disk if line.strip() and line in kept) == sum(1 for line in disk if line.strip())


def test_a_sample_of_a_large_file_keeps_at_least_99_percent_of_its_lines() -> None:
    rng = random.Random(7)
    pieces = [" * item", "<a href='x'>y</a>", '  "k": [1, 2],', "", "x" * 300, "}", "  int a = 1;  // c", "\t\ttabbed"]
    text = "\n".join(rng.choice(pieces) for _ in range(5000)) + "\n"
    disk = text.split("\n")
    kept = _read_back(text)
    verbatim = sum(1 for want, got in zip(disk, kept) if want == got)
    assert verbatim / len(disk) >= 0.99
    assert len(plain_text_to_blocks(text).blocks) > 1, "the sample must cross window boundaries"


def test_a_line_longer_than_a_window_is_one_line_again_when_read_back() -> None:
    long = "a " * (WINDOW_CHARS * 2)
    text = f"before\n{long.rstrip()}\nafter\n"
    kept = _read_back(text)
    assert kept[0] == "before"
    assert kept[1] == long.rstrip()
    assert kept[2] == "after"


def test_a_form_feed_or_unicode_separator_does_not_shift_the_lines_after_it() -> None:
    text = "one\f two\nthree\u2028four\nfive\n"
    assert _read_back(text) == ["one\f two", "three\u2028four", "five"]


def test_blank_lines_between_windows_are_still_counted() -> None:
    text = "first\n" + "\n" * 5000 + "last\n"
    kept = _read_back(text)
    assert kept[0] == "first"
    assert kept[-1] == "last"
    assert len(kept) == 5002
