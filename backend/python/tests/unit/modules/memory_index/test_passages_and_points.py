"""A part's passages (B1) and what each of its points says: who said it, where its text came from, what it leads to."""
from __future__ import annotations

import pytest

from app.modules.memory_index.exact_field import CanonicalLineOnly
from app.modules.memory_index.items import MemoryItem, PartitionKey, payload_of
from app.modules.memory_index.passages import OVERLAP_CHARS, PASSAGE_CHARS, passages
from app.services.vector_db.collection_epoch import Fence

P = PartitionKey("person", "u1")
SAID = 1_766_400_000_000


def _covered(text: str, spans: tuple[tuple[int, int], ...]) -> bool:
    seen = [False] * len(text)
    for a, b in spans:
        seen[a:b] = [True] * (b - a)
    return all(seen)


def test_a_short_part_is_one_passage_and_an_empty_one_none() -> None:
    assert passages("I moved to Pune.") == ((0, 16),)
    assert passages("x" * PASSAGE_CHARS) == ((0, PASSAGE_CHARS),)
    assert passages("") == ()


@pytest.mark.parametrize("text", [
    "word " * 2000,
    ("A sentence that ends here. " * 300),
    ("para one line\n\n" * 400),
    "x" * 5000,  # no break at all: hard cuts
])
def test_a_long_part_is_overlapping_windows_that_cover_all_of_it(text: str) -> None:
    spans = passages(text)
    assert len(spans) > 1
    assert _covered(text, spans)
    assert len(set(spans)) == len(spans)
    for (a, b), (c, _) in zip(spans, spans[1:], strict=False):
        assert b - a <= PASSAGE_CHARS
        assert c < b, "each window overlaps the one before"
        assert b - c <= OVERLAP_CHARS + 1
    assert spans[-1][1] == len(text)


def test_a_window_ends_at_a_break_in_its_last_quarter() -> None:
    text = ("Short sentence number one. " * 100)
    for _a, b in passages(text)[:-1]:
        assert text[b - 2:b] == ". "


def test_a_passage_point_says_its_speaker_origin_kind_part_and_time() -> None:
    line = "pasted text here and my own words"
    item = MemoryItem("k1", P, "part", "v.p1", line, "personal", "active", said_at_ms=SAID,
                      spans=((0, 16), (17, len(line)), (0, len(line))), speaker="user",
                      origins=((0, 16, "pasted"), (16, len(line), "typed")))
    fence = Fence("memory", "e1")
    metas = [payload_of("o" * 24, item, span, fence, "m", CanonicalLineOnly())["metadata"] for span in item.point_spans()]
    assert [m["origin"] for m in metas] == ["pasted", "typed", "mixed"]
    for m in metas:
        assert (m["speaker"], m["keyKind"], m["partId"], m["saidAt"]) == ("user", "passage", "k1", SAID)
        assert type(m["saidAt"]) is int
    answer = MemoryItem("k2", P, "part", "v", "an answer", "personal", "active", said_at_ms=SAID, speaker="assistant")
    meta = payload_of("o" * 24, answer, (0, 9), fence, "m", CanonicalLineOnly())["metadata"]
    assert meta["speaker"] == "assistant" and "origin" not in meta


def test_a_derived_key_leads_to_another_part_and_a_passage_to_its_own() -> None:
    key = MemoryItem("f1", P, "claim", "v", "lives in Pune", "personal", "active", said_at_ms=SAID, key_kind="key", part_id="k1")
    meta = payload_of("o" * 24, key, (0, 13), Fence("memory", "e1"), "m", CanonicalLineOnly())["metadata"]
    assert (meta["keyKind"], meta["partId"], meta["itemId"]) == ("key", "k1", "f1")
    with pytest.raises(ValueError):
        MemoryItem("f1", P, "claim", "v", "x", "personal", "active", said_at_ms=SAID, key_kind="key")
    with pytest.raises(ValueError):
        MemoryItem("k1", P, "part", "v", "x", "personal", "active", said_at_ms=SAID, part_id="other")
    with pytest.raises(ValueError):
        MemoryItem("k1", P, "part", "v", "x", "personal", "active", said_at_ms=SAID, speaker="tool")
    with pytest.raises(ValueError):
        MemoryItem("k1", P, "part", "v", "x", "personal", "active", said_at_ms=SAID, origins=((0, 1, "web"),))


def test_the_new_fields_are_indexed_on_the_memory_collection() -> None:
    from app.services.vector_db.memory_fields import MEMORY_PAYLOAD_INDEXES

    names = dict(MEMORY_PAYLOAD_INDEXES)
    for field in ("metadata.speaker", "metadata.origin", "metadata.keyKind", "metadata.partId"):
        assert names[field] == {"type": "keyword"}
    assert names["metadata.saidAt"] == {"type": "integer"}
