"""MEM-V2-CIT-5: answer citations stored before the answer path emitted `blockId` and `blockHash` get them where the
cited block is still found at its position and its text matches; every other citation is left as it is (CIT-09)."""

from __future__ import annotations

import hashlib
import logging

import pytest

from app.modules.citation_verifier import backfill as b
from app.modules.citation_verifier.backfill import locate_blocks
from app.modules.citation_verifier.verifier import SourceBlock
from app.utils.citation_fields import block_hash
from tests.unit.modules.citation_verifier.test_verifier import SECRET, FakeSource

TEXT = "The quarterly budget review moved to the third week of March for every team."
OTHER = "Nothing in this paragraph repeats the words the citation rests on at all."


def _hash(text: str) -> str:
    return block_hash(hashlib.sha256(text.encode()).hexdigest())


def at(index: int, block_id: str, text: str | None, *, kind: str = "text", hashed: bool = True) -> SourceBlock:
    return SourceBlock(id=block_id, type=kind, hash=_hash(text or block_id) if hashed else None, text=text, index=index)


def legacy(**fields: object) -> dict[str, object]:
    """An answer citation as stored before CIT-1b: its position (`blockNum`, 1-based) and its block's text, no block id."""
    base: dict[str, object] = {
        "citationId": "c1", "recordId": "rec-1", "blockNum": [3], "blockType": "text", "blockText": TEXT,
    }
    return {**base, **fields}


@pytest.fixture
def source() -> FakeSource:
    s = FakeSource()
    s.put("rec-1", [at(0, "b0", OTHER), at(1, "b1", OTHER), at(2, "b2", TEXT)])
    return s


async def test_the_block_at_the_position_whose_text_matches_gives_its_id_and_hash(source: FakeSource) -> None:
    assert await locate_blocks([legacy()], source) == [{"citationId": "c1", "blockId": "b2", "blockHash": _hash(TEXT)}]


async def test_whitespace_and_unicode_form_alone_still_match(source: FakeSource) -> None:
    spaced = "  The quarterly budget review moved to the third week\nof March for every team. "
    assert await locate_blocks([legacy(blockText=spaced)], source) == [
        {"citationId": "c1", "blockId": "b2", "blockHash": _hash(TEXT)},
    ]


async def test_a_block_whose_hash_is_not_known_gives_its_id_alone() -> None:
    s = FakeSource()
    s.put("rec-1", [at(2, "b2", TEXT, hashed=False)])
    assert await locate_blocks([legacy()], s) == [{"citationId": "c1", "blockId": "b2"}]


async def test_a_code_block_matches_on_its_text() -> None:
    s = FakeSource()
    s.put("rec-1", [at(0, "k0", "def f():\n    return 1", kind="code")])
    assert await locate_blocks([legacy(blockNum=[1], blockType="code", blockText="def f():\n    return 1")], s) == [
        {"citationId": "c1", "blockId": "k0", "blockHash": _hash("def f():\n    return 1")},
    ]


@pytest.mark.parametrize(
    ("why", "citation"),
    [
        ("the text at the position is another (the record was edited)", legacy(blockText=OTHER + " Edited.")),
        ("the position holds another block now", legacy(blockNum=[1])),
        ("no block at the position", legacy(blockNum=[9])),
        ("a position of 0 is the indexer's default, not a block", legacy(blockNum=[0])),
        ("no position", legacy(blockNum=None)),
        ("a position that is not a number", legacy(blockNum=["3"])),
        ("a row number of a sheet: not a text block", legacy(blockType="table_row")),
        ("no stored text to match", legacy(blockText="")),
        ("already has a block id", legacy(blockId="b2")),
        ("a web page names no record", legacy(citationType="web|url")),
        ("a live read names no record", legacy(recordId="live:abc")),
        ("a chat names no record", legacy(sourceKind="chat")),
        ("a deleted record's citation keeps no text", legacy(recordDeleted=True)),
        ("no citation id", legacy(citationId="")),
    ],
)
async def test_anything_else_is_left_as_it_is_and_no_quote_is_invented(
    source: FakeSource, why: str, citation: dict[str, object],
) -> None:
    assert await locate_blocks([citation], source) == [], why


async def test_text_that_only_contains_the_cited_text_is_no_match(source: FakeSource) -> None:
    """Matching is the whole block, never a part of it: a backfill never invents a span (CIT-09's negative control)."""
    assert await locate_blocks([legacy(blockText="third week of March")], source) == []


@pytest.mark.parametrize("status", ["IN_PROGRESS", "QUEUED", "FAILED", "EMPTY"])
async def test_a_record_not_indexed_now_is_left(status: str) -> None:
    s = FakeSource()
    s.put("rec-1", [at(2, "b2", TEXT)], status=status)
    assert await locate_blocks([legacy()], s) == []


async def test_a_deleted_or_missing_record_is_left(source: FakeSource) -> None:
    source.put("rec-2", [at(2, "b2", TEXT)], deleted=True)
    assert await locate_blocks([legacy(recordId="rec-2"), legacy(citationId="c2", recordId="rec-9")], source) == []


async def test_stored_content_of_another_shape_is_left(source: FakeSource) -> None:
    source.missing_content = True
    assert await locate_blocks([legacy()], source) == []


async def test_a_read_that_fails_raises_so_nothing_is_taken_for_absent(source: FakeSource) -> None:
    """An outage is not an absence: the caller keeps its place and tries the batch again."""
    source.fail_blocks = True
    with pytest.raises(TimeoutError):
        await locate_blocks([legacy()], source)


async def test_a_group_is_never_matched_by_position(source: FakeSource) -> None:
    source.put("rec-1", [SourceBlock(id="g2", type="group", hash=None, text=TEXT, index=2)])
    assert await locate_blocks([legacy()], source) == []


async def test_each_record_is_read_once_for_all_its_citations(source: FakeSource) -> None:
    cs = [legacy(citationId=f"c{i}") for i in range(5)] + [legacy(citationId="x", blockNum=[2], blockText=OTHER)]
    got = await locate_blocks(cs, source)
    assert {c["citationId"]: c["blockId"] for c in got} == {**{f"c{i}": "b2" for i in range(5)}, "x": "b1"}
    assert (source.state_reads, source.block_reads) == (1, 1)


async def test_malformed_entries_cost_only_themselves(source: FakeSource) -> None:
    got = await locate_blocks(["not a citation", None, {"citationId": 3}, legacy()], source)  # type: ignore[list-item]
    assert [c["citationId"] for c in got] == ["c1"]


async def test_no_text_reaches_a_log_line(source: FakeSource, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await locate_blocks([legacy(), legacy(citationId="c2", blockText=OTHER + SECRET)], source)
    for record in caplog.records:
        line = record.getMessage() + str(record.__dict__)
        assert TEXT not in line and SECRET not in line


def test_the_bound_is_the_routes() -> None:
    from app.api.routes.citation_verification import MAX_CITATIONS_PER_REQUEST

    assert b.MAX_CITATIONS_PER_REQUEST == MAX_CITATIONS_PER_REQUEST
