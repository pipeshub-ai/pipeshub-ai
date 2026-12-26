"""The Python and the Node reader of a dashboard definition answer alike, beyond the shared vectors.

Each document is a stored definition with a few parts removed, renamed, replaced or moved. Both readers must give the
same definition, or refuse with the same code, place and word; so must the reasons for each tile not supported. Only the
Python reader takes a draft; what it cleaned, the Node reader must take as it is.
"""

from __future__ import annotations

import copy
import json
import os
import random
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from app.modules.dashboards.contract import (
    DefinitionRefused,
    Refusal,
    check_draft,
    check_stored,
    read_stored,
)
from app.modules.retrieval.record_fields import canonical_field, canonical_record_type
from harness_core.contracts.canonical_json import canonical_json
from tests.unit.modules.dashboards.support import is_hidden, refused_mark
from tests.unit.modules.retrieval.test_record_query_pack_aliases import (
    AliasPack,
    _install,
)

from .support import node_available, run_node

# Where Node is required a missing one fails the run below instead.
pytestmark = [
    pytest.mark.skipif(node_available() is not None and os.environ.get("PXH_REQUIRE_NODE") != "1", reason=str(node_available())),
    pytest.mark.timeout(120),  # thousands of documents through a second process: 20 s on a quick machine
]

VECTORS = Path(__file__).resolve().parents[5] / "contracts" / "dashboards" / "vectors"
STORED = json.loads((VECTORS / "stored" / "v1.json").read_text(encoding="utf-8"))
READERS = {"stored": check_stored, "show": read_stored}
# Letters of Unicode 16 that compose, which one language knows before the other: neither may change them.
NEWER = [chr(0x16D63) + chr(0x16D67), chr(0x113C2) + chr(0x113C9)]
ACCENT, NEXT_LINE, MARK, SMILE, LAST = map(chr, (0x301, 0x85, 0xFEFF, 0x1F600, 0xFFFF))
ODD = [
    None, True, False, 0, 1, 1.0, 1.5, -0.0, 60, 2**53, 2**53 + 1, 1e300, "", " ", "x", "me", "t1", " t2", "Status ", "high", "New York", "due  ASC",
    "due asc\n", "amount", "amount asc", "story_points", "OPPORTUNITY", "a\r\nb\n\n\nc\n", "a\rb", "a\tb", "SalaryOfAlice", "now", "now-24h", "2100-02-29", "\u202ea", "a\u2028", "\u2029a\n", "\u200b", "\u3164 ", "\ufeff\u200d", "\u200fa", "a\u2069b", *NEWER, "today-007d", "now-0h", " k", "2026-02-30", "2024-02-29", "today+1h", "START_OF_WEEK", "a" + ACCENT, "a" + NEXT_LINE, MARK + "x", SMILE * 200, SMILE * 201, SMILE * 1000, SMILE * 1001, [], {}, [[]], [{}],
    ["a", "a "], ["me"], {"op": "count"}, {"not": {"field": "status", "missing": True}}, {"is": "me", "role": "creator"}, {"ids": ["a"], "missing": True},
]


def _places(node: object, at: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    children = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    return [at, *(p for key, child in children for p in _places(child, (*at, key)))]


def _changed(rng: random.Random) -> tuple[str, dict[str, Any]]:
    form = rng.choice(list(READERS))
    raw = copy.deepcopy(STORED)
    words = sorted({step for place in _places(STORED) for step in place if isinstance(step, str)})
    for _ in range(rng.choice((1, 1, 1, 2, 3))):
        *way, last = rng.choice(_places(raw)[1:])
        node: Any = raw
        for step in way:
            node = node[step]
        action = rng.choice(("odd", "odd", "moved", "removed", "added", "renamed"))
        if action == "removed":
            del node[last]
        elif action == "odd":
            node[last] = copy.deepcopy(rng.choice(ODD))
        elif action == "moved":
            other: Any = STORED
            for step in rng.choice(_places(STORED)[1:]):
                other = other[step]
            node[last] = copy.deepcopy(other)
        elif isinstance(node, dict):
            value = node.pop(last) if action == "renamed" else copy.deepcopy(rng.choice(ODD))
            node[rng.choice([*words, "constructor", "Zeta", "SalaryOfAlice", "amount", "a-b", ACCENT, SMILE, LAST])] = value
        else:
            node.append(copy.deepcopy(node[last]))
    return form, raw


def _wire(refusal: Refusal) -> dict[str, str]:
    return {k: v for k, v in (("code", refusal.code), ("path", refusal.path), ("use", refusal.use)) if v is not None}


def _python(form: str, text: str) -> dict[str, Any]:
    try:
        definition = READERS[form](json.loads(text))
    except DefinitionRefused as exc:
        return {"refused": _wire(exc.refusal)}
    return {
        "kept": canonical_json(definition.data).decode("utf-8"),
        "unsupported": [list(one) for one in definition.unsupported.items()],
    }


def _same_answers(documents: list[tuple[str, str]]) -> list[dict[str, Any]]:
    python = [_python(form, text) for form, text in documents]

    node = run_node("dashboard", [{"form": form, "json": text} for form, text in documents])

    apart = [
        (form, text, mine, theirs)
        for (form, text), mine, theirs in zip(documents, python, (json.loads(r["canonical"]) for r in node), strict=True)
        if mine != theirs
    ]
    assert not apart, f"{len(apart)} of {len(documents)}; the first: {apart[0]}"
    return python


@pytest.mark.parametrize("seed", [20260101, 20261225])
def test_both_readers_answer_alike_whatever_was_changed(seed: int) -> None:
    rng = random.Random(seed)
    python = _same_answers([(form, json.dumps(raw)) for form, raw in (_changed(rng) for _ in range(4000))])
    codes = Counter(answer["refused"]["code"] if "refused" in answer else "read" for answer in python)
    assert codes["read"] > 200 and len(codes) >= 12, codes


def _in_every_place(*names: str) -> list[tuple[str, str]]:
    documents = []
    for place in _places(STORED)[1:]:
        for name in names:
            raw = copy.deepcopy(STORED)
            node: Any = raw
            for step in place[:-1]:
                node = node[step]
            node[place[-1]] = name
            documents.append(("stored", json.dumps(raw)))
    return documents


def test_a_word_with_an_answer_of_its_own_gets_it_alike_in_every_place() -> None:
    answers = _same_answers(_in_every_place("amount", "amount desc", "container", "organization", "now", "me", "2100-02-29", "today-007d", "now-0h"))

    codes = Counter(answer["refused"]["code"] for answer in answers if "refused" in answer)
    assert min(codes["not_offered"], codes["misplaced"]) > 10, codes


def test_both_stop_reading_at_the_same_depth() -> None:
    answers = _same_answers([("stored", json.dumps(STORED)[:-1] + f', "refreshSeconds": {"[" * n}{"]" * n}}}') for n in range(1, 60)])

    assert Counter(answer["refused"]["code"] for answer in answers) == {"wrong_value": 32, "too_deep": 27}


def test_a_name_only_a_domain_pack_knows_is_unknown_to_both(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, AliasPack("sample", {"story_points": "points"}, {"OPPORTUNITY": "DEAL"}))
    assert (canonical_field("story_points"), canonical_record_type("OPPORTUNITY")) == ("points", "DEAL")

    answers = _same_answers(_in_every_place("story_points", "Story Points", "OPPORTUNITY", "opportunity", "story_points desc"))

    assert sum("refused" in answer for answer in answers) > 200
    assert not [answer for answer in answers if "use" in answer.get("refused", {})]


def _page(text: str, title: str = "T") -> dict[str, Any]:
    return {**STORED, "title": title, "queries": {"q": {"where": []}}, "tiles": [
        {"id": "t1", "type": "number", "title": "N", "width": "half", "query": "q"}, {"id": "t2", "type": "text", "title": "T", "width": "half", "text": text}]}


def _verdicts(pages: list[dict[str, Any]], *at: str | int) -> list[str]:
    out = []
    for answer in _same_answers([("stored", json.dumps(page)) for page in pages]):
        node: Any = answer["refused"]["code"] if "refused" in answer else json.loads(answer["kept"])
        for step in () if isinstance(node, str) else at:
            node = node[step]
        out.append(node if "refused" in answer else f"kept {node}")
    return out


def test_the_marks_that_are_refused_and_the_ones_that_show_nothing_are_the_same_to_both() -> None:
    of_interest = [code for code in range(0x10000) if refused_mark(code) or is_hidden(code)]
    codes = sorted({max(code + step, 0) for code in of_interest for step in (-1, 0, 1)} | {0x1F600, 0xE0001})
    codes = [code for code in codes if code not in (0x0A, 0x0D)]

    alone = _verdicts([_page("x", title=chr(code)) for code in codes], "title")
    beside = _verdicts([_page("x", title=f"a{chr(code)}b") for code in codes], "title")

    assert [code for code, verdict in zip(codes, alone, strict=True) if verdict == "wrong_value"] == [c for c in codes if refused_mark(c) or is_hidden(c)]
    assert [code for code, verdict in zip(codes, beside, strict=True) if verdict == "wrong_value"] == [c for c in codes if refused_mark(c)]


@pytest.mark.parametrize("newer", NEWER, ids=["U+16D63 U+16D67", "U+113C2 U+113C9"])
def test_neither_reader_rewrites_a_stored_text_only_one_of_them_can_compose(newer: str) -> None:
    # Two services that kept one value in two forms would match different records with it.
    page = _page(f"{newer}\n\n{newer}", newer)
    page["queries"]["q"]["where"] = [{"field": "labels", "in": [newer * 100, "e" + ACCENT]}, {"container": {"ids": [newer, "e" + ACCENT]}}]

    answers = _same_answers([(form, json.dumps(page)) for form in READERS])

    assert [answer["kept"] for answer in answers] == [canonical_json(page).decode("utf-8")] * 2


# Letters of many scripts, marks that join or reorder, what shows nothing, spaces of every kind and line endings.
PIECES = [
    *map(chr, (0x20, 0xA0, 0x3000, 0xFEFF, 0x200B, 0xAD, 0x180E, 0x301, 0x323, 0x3099, 0x1100, 0x1161, 0x11A8, 0xE000, 0x1F600, 0x2126, 0xFB2C, 0x1D160)),
    "\n", "\n\n\n", "\r", "\r\n", "e", "a b", "me", "now",
]


def _text(rng: random.Random, most: int) -> str:
    def piece() -> str:
        if rng.random() < 0.6:
            return rng.choice(PIECES)
        letter = chr(rng.randrange(0xA0, 0x30000))
        return "x" if unicodedata.category(letter) in ("Cc", "Cn", "Cs") or refused_mark(ord(letter)) else letter

    text = "".join(piece() for _ in range(rng.choice((1, 3, 10, 40))))
    return text * (most // len(text)) if rng.random() < 0.1 else text


def _draft(rng: random.Random) -> dict[str, Any]:
    def line() -> str:
        return " ".join(_text(rng, 200).splitlines())

    where = [{"field": "labels", "in": [line() for _ in range(rng.randint(1, 3))]}]
    if rng.random() < 0.3:
        where.append({"container": {"ids": [unicodedata.normalize("NFC", line()).strip()]}})
    return {**STORED, "title": line(), "queries": {"q": {"where": where}}, "tiles": [
        {"type": "number", "title": line(), "width": "half", "query": "q"}, {"type": "text", "title": line(), "width": "half", "text": _text(rng, 1000)},
    ]}


def test_what_python_cleaned_node_takes_as_it_is() -> None:
    rng = random.Random(20261226)
    ready, changed = [], 0
    for draft in (_draft(rng) for _ in range(3000)):
        try:
            cleaned = check_draft(draft).data
        except DefinitionRefused:
            continue
        changed += cleaned != draft
        tiles = [{"id": f"t{place + 1}", **tile} for place, tile in enumerate(cleaned["tiles"])]
        ready.append(canonical_json({**cleaned, "tiles": tiles}).decode("utf-8"))

    assert len(ready) > 1000 and changed > 800
    assert [answer.get("kept") for answer in _same_answers([("stored", text) for text in ready])] == ready
