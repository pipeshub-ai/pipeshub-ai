"""A first passage larger than the evidence share is shown trimmed on a compact profile: its start, cut at a word
or grapheme boundary and marked, under its ref; never a sliver, and never a block link the reader was not shown."""

from __future__ import annotations

import unicodedata

import pytest

from app.agents.chat_modes.evidence import (
    _MIN_TRIMMED_TOKENS,
    _trimmed,
    passages_from_units,
)
from app.ai_mode.tokens import estimate_tokens
from app.utils.chat_helpers import CitationRefMapper

_URL = "https://app.test/record/rec-a/preview#blockIndex="


def _unit(text: str) -> dict:
    return {"virtual_record_id": "vr-a", "block_web_url": f"{_URL}0", "content": text,
            "metadata": {"recordId": "rec-a", "recordName": "Doc A"}}


def _group(texts: list[str]) -> dict:
    children = [{"block_index": i, "content": t} for i, t in enumerate(texts)]
    return {"virtual_record_id": "vr-a", "block_web_url": f"{_URL}0", "content": ("Table", children),
            "metadata": {"recordId": "rec-a", "recordName": "Doc A"}}


class TestTheTrim:
    def test_a_passage_over_the_share_shows_its_start_under_its_ref(self) -> None:
        mapper = CitationRefMapper()
        text = "Clause one says the supplier delivers within fourteen weeks. " * 60
        [passage] = passages_from_units([_unit(text)], {}, mapper, max_tokens=200, trim_first=True)
        assert passage.ref == "ref1" and passage.text.endswith(" …") and text.startswith(passage.text[:-2])
        assert passage.tokens <= 200
        assert passages_from_units([_unit(text)], {}, CitationRefMapper(), max_tokens=200) == [], "untrimmed: none"

    def test_a_share_too_small_for_a_useful_start_shows_nothing(self) -> None:
        # Below the minimum the passage would be a title and a sliver.
        text = "Clause one says the supplier delivers within fourteen weeks. " * 60
        assert passages_from_units([_unit(text)], {}, CitationRefMapper(), max_tokens=45, trim_first=True) == []
        assert _trimmed("ref1", "Doc A", text, 45) is None
        kept = _trimmed("ref1", "Doc A", text, 120)
        assert kept is not None and estimate_tokens(kept) >= _MIN_TRIMMED_TOKENS

    def test_a_trimmed_passage_of_several_blocks_keeps_only_the_links_it_shows(self) -> None:
        texts = [f"Row {i}: the obligation of the supplier with its clause and its notice term." for i in range(40)]
        [passage] = passages_from_units([_group(texts)], {}, CitationRefMapper(), max_tokens=150, trim_first=True)
        shown_rows = {int(t.split(":")[0].split()[1]) for _, t in passage.blocks}
        assert passage.blocks and shown_rows == {i for i, t in enumerate(texts) if t in passage.text}
        assert all(text in passage.text for _, text in passage.blocks), "no link to a block the reader did not see"
        assert len(passage.blocks) < len(texts)


def _bad_cut(body: str, rest: str) -> bool:
    nxt = rest[:1]
    return bool(nxt) and (
        unicodedata.category(nxt) in ("Mn", "Mc", "Me") or nxt in ("‍", "️")
        or body.endswith(("्", "‍"))
        or (0x1F1E6 <= ord(nxt) <= 0x1F1FF and sum(1 for c in body[::-1][:2] if 0x1F1E6 <= ord(c) <= 0x1F1FF) % 2 == 1)
    )


@pytest.mark.parametrize("text", [
    "यात्रा नीति के सभी नियम और उनकी शर्तें " * 40,          # Devanagari with spaces
    "क्षत्रियज्ञानविज्ञानस्वास्थ्य" * 60,                     # Devanagari without spaces: conjuncts and viramas
    "👩‍👩‍👧‍👦🇮🇳🇯🇵🏳️‍🌈" * 80,                                    # ZWJ emoji and flags
    "naïve café résumé coöperate " * 60,                        # combining accents (decomposed below)
    "の数据保护条例と個人情報の取り扱いに関する規定" * 60,        # CJK without spaces
])
def test_a_cut_never_splits_what_a_reader_sees_as_one_character(text: str) -> None:
    text = unicodedata.normalize("NFD", text)
    for cap in range(60, 400, 7):
        trimmed = _trimmed("ref1", "Doc", text, cap)
        if trimmed is None:
            continue
        body = trimmed[: -len(" …")]
        assert text.startswith(body)
        assert not _bad_cut(body, text[len(body):]), (cap, body[-6:])


def test_a_cut_prefers_the_last_space() -> None:
    text = "alpha beta gamma delta epsilon " * 50
    trimmed = _trimmed("ref1", "Doc", text, 100)
    assert trimmed is not None and trimmed[: -len(" …")].split(" ")[-1] in {"alpha", "beta", "gamma", "delta", "epsilon"}
