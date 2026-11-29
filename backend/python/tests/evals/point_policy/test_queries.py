"""Query construction: targets, hold-out, ambiguity."""
import random

from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from tests.evals.point_policy.queries import (
    Corpus,
    QueryLimits,
    build_queries,
    normalized,
    question_candidates,
    question_is_held_out,
    row_cells,
    word_window,
    words,
)
from tests.evals.point_policy.sample import SampleRecord, synthetic_records


def _record(vrid: str, *blocks: Block) -> SampleRecord:
    return SampleRecord(vrid, BlocksContainer(blocks=list(blocks)))


def _text(bid: str, text: str, index: int = 0) -> Block:
    return Block(id=bid, index=index, type=BlockType.TEXT, format=DataFormat.TXT, data=text)


def _row(bid: str, text: str, index: int = 0) -> Block:
    return Block(id=bid, index=index, type=BlockType.TABLE_ROW, format=DataFormat.JSON, parent_index=0,
                 data={"row_natural_language_text": text, "row_number": index})


def test_a_window_is_a_strict_contiguous_part_of_the_text() -> None:
    text = "The quarterly billing review found nine duplicate invoices from the Lisbon office."
    w = word_window(text, 0.7, 6, random.Random(1))
    assert w is not None and f" {w} " in f" {' '.join(words(text))} "
    assert 6 <= len(w.split()) < len(words(text))


def test_a_text_too_short_for_a_window_has_none() -> None:
    assert word_window("one two three four five six", 0.7, 6, random.Random(0)) is None


def test_row_cells_reads_key_value_rows_and_rejects_prose() -> None:
    assert row_cells("Name: Avery Stone, City: Oslo, Amount: 1,200") == [
        ("Name", "Avery Stone"), ("City", "Oslo"), ("Amount", "1,200")]
    assert row_cells("Avery Stone from Oslo spent 1,200 dollars on travel.") == []
    assert row_cells("Note: only one pair") == []


def test_corpus_counts_whole_word_runs_only() -> None:
    corpus = Corpus(["alpha beta gamma", "beta gamma delta"], stored_points=["Alpha beta gamma."])
    assert corpus.occurrences("beta gamma") == 2
    assert corpus.occurrences("eta gam") == 0
    assert not corpus.unique("beta gamma")
    assert corpus.is_point("alpha, BETA gamma")
    assert corpus.unique("gamma delta")


def test_every_query_names_one_block_and_is_never_a_stored_point() -> None:
    records = synthetic_records(6, seed=3)
    stored = [s for r in records for b in r.blocks.blocks for s in [b.data if isinstance(b.data, str) else ""]]
    queries = build_queries(records, stored, QueryLimits(), min_block_words=100, seed=3)
    kinds = {q.kind for q in queries}
    assert {"sentence_long", "sentence_short", "row_cell"} <= kinds
    blocks = {b.id: b for r in records for b in r.blocks.blocks}
    for q in queries:
        block = blocks[q.target_block_id]
        source = block.data if isinstance(block.data, str) else block.data["row_natural_language_text"]
        if q.kind.startswith("sentence"):
            assert normalized(q.text) in normalized(source)
            assert normalized(q.text) != normalized(source)
        if q.kind == "row_cell":
            assert normalized(q.text.split(" ", 1)[1]) in normalized(source)


def test_sentence_kind_follows_the_block_length_threshold() -> None:
    long_text = " ".join(f"Sentence {i} talks about the archive of item {i * 7} in depth today." for i in range(12))
    short_text = "The Oslo badge office opens at nine for every new hire on Monday mornings."
    rec = _record("v", _text("long", long_text, 0), _text("short", short_text, 1))
    queries = build_queries([rec], [], QueryLimits(sentence_long=2, sentence_short=1, row=0), 100, seed=1)
    assert {(q.kind, q.target_block_id) for q in queries} == {("sentence_long", "long"), ("sentence_short", "short")}


def test_a_sentence_shared_by_two_blocks_gives_no_query() -> None:
    same = "The Oslo badge office opens at nine for every new hire on Monday mornings."
    recs = [_record("a", _text("a1", same)), _record("b", _text("b1", same))]
    assert build_queries(recs, [], QueryLimits(row=0), 100, seed=0) == []


def test_a_cell_value_found_in_two_rows_is_not_used() -> None:
    rec = _record("v", _row("r1", "Name: Avery, City: Oslo", 0), _row("r2", "Name: Blake, City: Oslo", 1))
    queries = build_queries([rec], [], QueryLimits(sentence_long=0, sentence_short=0, row=5), 100, seed=0)
    assert {(q.text, q.target_block_id) for q in queries} == {("Name Avery", "r1"), ("Name Blake", "r2")}


def test_prose_rows_get_phrase_queries() -> None:
    rec = _record("v", _row("r1", "Avery Stone travelled from Oslo to Lima and spent twelve hundred dollars on fares."))
    (q,) = build_queries([rec], [], QueryLimits(sentence_long=0, sentence_short=0, row=1), 100, seed=0)
    assert q.kind == "row_phrase" and q.target_block_id == "r1"


def test_question_candidates_prefer_long_blocks() -> None:
    rec = _record("v", _text("short", "word " * 40, 0), _text("long", "word " * 200, 1))
    assert [c[1] for c in question_candidates([rec], 1, 100, seed=0)] == ["long"]


def test_a_question_copying_the_passage_is_not_held_out() -> None:
    passage = "The Lisbon office archived nine hundred old invoices before the billing review."
    assert not question_is_held_out("Which office archived nine hundred old invoices before the review?", passage)
    assert question_is_held_out("Where were old bills stored ahead of the audit?", passage)
