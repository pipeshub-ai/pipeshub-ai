"""The last-resort token cut is byte-identical to the cut before written syllables were kept whole: for every text in
cloud and gpu_large, and for text with no marks or joiners in the modes that keep syllables whole (cpu, gpu_small).
Keeping them whole costs normal text nothing measurable.

The golden file holds, per text and ceiling, the lengths of the pieces the cut made before that change (generated on
its code). Regenerate only for an intended change to the cut:

    PYTHONPATH=$PWD python -m tests.unit.modules.transformers.test_vectorstore_chunk_golden --write
"""

from __future__ import annotations

import json
import os
import random
import sys
import threading
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.modules.transformers import vectorstore

if TYPE_CHECKING:
    from collections.abc import Callable

GOLDEN = Path(__file__).parent / "fixtures" / "chunk_cut_golden.json"
CEILINGS = (7, 13, 50, 512)
_WORDS = ["invoice", "pump", "station", "report", "quarterly", "budget", "Tokyo", "office", "1,284.50", "2026-11-30"]
_CODE = ["def", "return", "self", "if", "None", "for", "in", "range(n):", "x[i]", "+=", "1", "{'k': v}", "#", "TODO"]


# Texts with marks or joiners, which only the cpu and gpu_small modes cut differently (syllables kept whole).
MARKED = ("arabic_harakat", "hebrew_niqqud", "thai", "vietnamese_nfd", "emoji_zwj", "hindi", "tamil")


def _texts() -> dict[str, str]:
    """Text of each kind the cut sees: without marks (English ... emoji) and with them (``MARKED``)."""
    rng = random.Random(20261207)

    def pick(pool: list[str] | str, n: int, sep: str = " ") -> str:
        return sep.join(rng.choice(pool) for _ in range(n))

    return {
        "english": pick(_WORDS, 600),
        "code": "\n".join(pick(_CODE, rng.randint(3, 9)) for _ in range(150)),
        "json": json.dumps([{"id": i, "name": pick(_WORDS, 3), "ok": i % 2 == 0} for i in range(80)]),
        "cjk": pick("会議記録第二四半期の報告担当者山田花子承認済み東京本社と大阪支店の連携", 1500, ""),
        "cyrillic": pick(["Журнал", "станции", "отчёт", "насосной", "обслуживания"], 500),
        "arabic": pick(["تقرير", "المحطة", "الميزانية", "الفاتورة"], 500),
        "accents": pick(["café", "étalonnage", "Größe", "naïve", "São", "Zürich", "señal"], 500),
        "emoji": pick(["ok", "👍", "🚀", "✅", "data", "🇮🇳", "x"], 700),
        "arabic_harakat": pick(["كِتَابٌ", "مَدْرَسَةٌ", "الْمَحَطَّةُ", "فَاتُورَةٌ"], 400),
        "hebrew_niqqud": pick(["שָׁלוֹם", "בְּרֵאשִׁית", "סֵפֶר", "מִכְתָּב"], 400),
        "thai": pick(["สวัสดี", "ประเทศไทย", "รายงาน", "งบประมาณ"], 400),
        "vietnamese_nfd": unicodedata.normalize("NFD", pick(["Tiếng", "Việt", "người", "trường", "được"], 500)),
        "emoji_zwj": pick(["👨\u200d👩\u200d👧", "🏳\ufe0f\u200d🌈", "👍🏽", "ok", "x"], 500),
        "hindi": pick(["भारत", "सरकार", "क्षेत्रीय", "अधिसूचना", "विद्यार्थियों", "क़ानून", "।"], 500),
        "tamil": pick(["தமிழ்நாடு", "அரசு", "அறிவிப்பு", "வெளியிட்டுள்ளது"], 400),
    }


def _cut(text: str, ceiling: int, tokenizer: bool) -> list[int]:
    if tokenizer:
        pieces = vectorstore._slice_on_character_boundaries(text, ceiling)
    else:
        real = vectorstore._token_encoder
        vectorstore._token_encoder = lambda: None  # type: ignore[assignment]
        try:
            pieces = vectorstore._slice_on_character_boundaries(text, ceiling)
        finally:
            vectorstore._token_encoder = real  # type: ignore[assignment]
    assert "".join(pieces) == text
    return [len(p) for p in pieces]


def _all_cuts() -> dict[str, list[int]]:
    paths = [False] + ([True] if vectorstore._token_encoder() is not None else [])
    return {
        f"{name}/{ceiling}/{'tokens' if tokenizer else 'bytes'}": _cut(text, ceiling, tokenizer)
        for name, text in _texts().items() for ceiling in CEILINGS for tokenizer in paths
    }


@pytest.mark.parametrize("mode", [None, "cloud", "gpu_large"])
def test_cloud_and_gpu_large_cut_every_text_exactly_as_before(mode: str | None, monkeypatch) -> None:
    _set_mode(monkeypatch, mode)
    golden = json.loads(GOLDEN.read_text())
    cuts = _all_cuts()
    assert any(key.endswith("/bytes") for key in cuts)
    for key, lengths in cuts.items():
        assert lengths == golden[key], key


@pytest.mark.parametrize("mode", ["cpu", "gpu_small"])
def test_the_modes_that_keep_syllables_whole_cut_text_without_marks_exactly_as_before(mode: str, monkeypatch) -> None:
    _set_mode(monkeypatch, mode)
    golden = json.loads(GOLDEN.read_text())
    cuts = _all_cuts()
    for key, lengths in cuts.items():
        if key.split("/")[0] not in MARKED:
            assert lengths == golden[key], key
    assert any(lengths != golden[key] for key, lengths in cuts.items() if key.startswith("hindi/")), "rule off"


def _set_mode(monkeypatch: pytest.MonkeyPatch, mode: str | None) -> None:
    if mode is None:
        monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    else:
        monkeypatch.setenv("PIPESHUB_AI_MODE", mode)


def _steps(work: Callable[[], object]) -> int:
    """How many bytecode instructions this thread runs for *work*: its cost in Python, the same on any machine."""
    steps = 0
    thread = threading.get_ident()

    def count(_code: object, _offset: int) -> None:
        nonlocal steps
        steps += threading.get_ident() == thread

    monitoring = sys.monitoring
    tool = next(i for i in range(6) if monitoring.get_tool(i) is None)
    monitoring.use_tool_id(tool, "chunk-cut-steps")
    try:
        monitoring.register_callback(tool, monitoring.events.INSTRUCTION, count)
        monitoring.set_events(tool, monitoring.events.INSTRUCTION)
        work()
    finally:
        monitoring.set_events(tool, 0)
        monitoring.register_callback(tool, monitoring.events.INSTRUCTION, None)
        monitoring.free_tool_id(tool)
    return steps


def _checks_every_character(pieces: list[str]) -> list[str]:
    """A costlier rule with the same cut for text without marks: it asks of each character, not of each piece's ends."""
    return pieces if not any(vectorstore._continues(" ", c) for piece in pieces for c in piece) else pieces[:]


def test_keeping_syllables_whole_costs_normal_text_nothing_measurable(monkeypatch) -> None:
    """In a mode that keeps syllables whole, the cut of text without marks at a model window (512), against the same
    cut with the rule replaced by a pass-through: the rule looks at the ends of the pieces, so it adds less than one
    step for five characters. Steps are counted, not timed; a pass over the text inside one C call would not show."""
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    text = "\n".join(t for name, t in _texts().items() if name not in MARKED) * 4
    real = vectorstore._whole_clusters

    def steps_with(rule: Callable[[list[str]], list[str]]) -> int:
        monkeypatch.setattr(vectorstore, "_whole_clusters", rule)
        return _steps(lambda: vectorstore._slice_on_character_boundaries(text, 512))

    steps_with(real)  # the first cut also loads the tokenizer and imports
    without = steps_with(lambda pieces: pieces)
    allowed = len(text) / 5
    assert 0 < steps_with(real) - without < allowed
    assert steps_with(_checks_every_character) - without > allowed, "the count would miss a costlier rule"


if __name__ == "__main__" and sys.argv[1:] == ["--write"]:
    GOLDEN.parent.mkdir(exist_ok=True)
    os.environ["PIPESHUB_AI_MODE"] = "cloud"  # the baseline is cloud's cut, whatever mode the shell exports
    cuts = _all_cuts()
    GOLDEN.write_text("{\n" + ",\n".join(f"{json.dumps(k)}: {json.dumps(cuts[k])}" for k in sorted(cuts)) + "\n}\n")
