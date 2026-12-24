"""How a record's blocks become points under EMBED_POINT_POLICY A (default), B, C and W."""

import math
from collections import Counter
from collections.abc import Callable, Iterator
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import AsyncMock

import pytest
from langchain_core.documents import Document

import app.modules.transformers.vectorstore as vs
from app.models.blocks import (
    Block,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockSubType,
    BlockType,
    DataFormat,
    GroupType,
)
from app.modules.transformers.transformer import ReconciliationContext, TransformContext
from tests.support.bound_org import bind_test_org
from tests.unit.modules.transformers.test_vectorstore_deep import _make_vectorstore_p1

LONG = " ".join(f"Sentence number {i} has some words in it to count." for i in range(20))

pytestmark = pytest.mark.usefixtures("bound_org")


@pytest.fixture
def bound_org() -> Iterator[str]:
    """These tests index for org "o"; the delete they trigger must run for it."""
    yield from bind_test_org("o")


def _points(policy: str | None, monkeypatch: pytest.MonkeyPatch, text: str = LONG,
            window: "vs._Window | None" = None) -> list[Document]:
    if policy:
        monkeypatch.setenv("EMBED_POINT_POLICY", policy)
    else:
        monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    return vs._build_text_documents([NS(id="b", index=3, data=text)], "v", "o", "en", window)


def _rows(n: int, tables: int = 1) -> list[Document]:
    return [
        Document(
            page_content=f"r{i}",
            metadata={"blockId": f"r{i}", "blockIndex": i, "blockType": "table_row",
                      **vs._row_group_meta(i * tables // n)},
        )
        for i in range(n)
    ]


def test_default_keeps_sentence_points_and_the_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _points(None, monkeypatch)
    assert vs._point_policy() == "A"
    assert len(docs) == 21
    assert docs[-1].metadata == {
        "virtualRecordId": "v", "blockId": "b", "blockIndex": 3, "orgId": "o",
        "isBlockGroup": False, "blockType": "text", "isBlock": True,
    }
    assert vs._row_group_meta(1) == {}


TABLE_TEXT = "Chart: Sales by region (bar)\nCategory axis: Region.\n| Region | Q1 | Q2 |\n| --- | --- | --- |\n" + "\n".join(
    f"| Acme Inc. East {i} | {i}.5 | {i}.25 |" for i in range(30)
)


def test_a_markdown_table_block_is_one_point_not_a_sentence_point_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    assert vs._word_count(TABLE_TEXT) > vs._min_words_for_sentence_embeddings()
    docs = _points(None, monkeypatch, TABLE_TEXT)
    assert [(d.page_content, d.metadata["isBlock"]) for d in docs] == [(TABLE_TEXT, True)]


@pytest.mark.parametrize(
    ("separator", "table"),
    [("| --- | --- |", True), ("|:---:|---:|", True), ("| - | - |", False), ("| -- | -- |", False)],
)
def test_only_a_separator_of_three_dashes_or_more_marks_a_table(separator: str, table: bool) -> None:
    assert vs._is_table_text(f"Intro line\n| a | b |\n{separator}\n| 1 | 2 |") is table


def test_prose_after_a_table_keeps_its_sentence_points(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _points(None, monkeypatch, TABLE_TEXT + "\n" + LONG)
    assert len(docs) > 1 and docs[-1].metadata["isBlock"]


PIPE_PROSE = "|x| is the absolute value. It must be positive. " + LONG


@pytest.mark.parametrize(
    ("text", "table"),
    [
        (TABLE_TEXT + "\n\n" + PIPE_PROSE, False),  # a blank line ends the table, even before a leading pipe
        (TABLE_TEXT + "\n\n\n", True),  # trailing blank lines are still a table only
        (TABLE_TEXT, True),
    ],
)
def test_a_blank_line_ends_the_table(text: str, table: bool) -> None:
    assert vs._is_table_text(text) is table


def test_pipe_led_prose_after_a_blank_line_keeps_its_sentence_points(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _points(None, monkeypatch, TABLE_TEXT + "\n\n" + PIPE_PROSE)
    assert len(docs) > 1 and docs[-1].metadata["isBlock"]


LONG_TABLE = "| Region | Q1 | Q2 |\n| --- | --- | --- |\n" + "\n".join(
    f"| Acme Inc. East {i} | {i}.5 | {i}.25 |" for i in range(400)
)


def _local_window(limit: int) -> "vs._Window":
    # A local model's window: counted by its own tokenizer, here cl100k plus the two special tokens.
    return vs._Window(limit, lambda texts: [vs._token_len(t) + 2 for t in texts])


@pytest.mark.parametrize("policy", [None, "W"])
def test_a_table_over_the_local_window_gets_row_pieces_that_repeat_the_header(
    policy: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = _local_window(512)
    docs = _points(policy, monkeypatch, LONG_TABLE, window=window)
    *pieces, block = docs
    assert block.page_content == LONG_TABLE and block.metadata["isBlock"]
    assert len(pieces) > 1
    head = "| Region | Q1 | Q2 |\n| --- | --- | --- |\n"
    assert all(p.page_content.startswith(head) and not p.metadata["isBlock"] for p in pieces)
    assert all(window.count([p.page_content])[0] <= window.limit for p in pieces)
    rows = [line for p in pieces for line in p.page_content.split("\n")[2:]]
    assert rows == LONG_TABLE.split("\n")[2:]  # every row once, whole and in order


def test_a_table_inside_the_local_window_stays_one_point(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _points(None, monkeypatch, TABLE_TEXT, window=_local_window(1024))
    assert [(d.page_content, d.metadata["isBlock"]) for d in docs] == [(TABLE_TEXT, True)]


def test_prose_before_a_table_keeps_its_sentence_points(monkeypatch: pytest.MonkeyPatch) -> None:
    text = LONG + "\n| a | b |\n| --- | --- |\n| 1 | 2 |"
    docs = _points(None, monkeypatch, text)
    sentences = [d.page_content for d in docs if not d.metadata["isBlock"]]
    assert len(sentences) == 20 and all("|" not in s for s in sentences)
    assert docs[-1].page_content == text


def test_table_parts_split_the_lead_the_header_and_the_rows() -> None:
    assert vs._table_parts(TABLE_TEXT) == (
        "Chart: Sales by region (bar)\nCategory axis: Region.",
        "| Region | Q1 | Q2 |\n| --- | --- | --- |",
        "\n".join(f"| Acme Inc. East {i} | {i}.5 | {i}.25 |" for i in range(30)),
    )
    assert vs._table_parts(LONG) is None


@pytest.mark.parametrize("raw", ["", "x", "D"])
def test_unknown_policy_falls_back_to_a(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", raw)
    assert vs._point_policy() == "A"


@pytest.mark.parametrize("policy", ["B", "C"])
def test_b_and_c_embed_one_point_per_block(policy: str, monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _points(policy, monkeypatch)
    assert [d.page_content for d in docs] == [LONG]
    assert docs[0].metadata["blockId"] == "b" and docs[0].metadata["isBlock"] is True


def test_block_over_the_limit_gets_only_the_windows_it_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    limit = vs._token_len(LONG) // 2 + 10
    docs = _points("B", monkeypatch, window=vs._Window(limit))
    assert len(docs) == 2
    assert "".join(d.page_content for d in docs) == LONG
    assert all(vs._token_len(d.page_content) <= limit for d in docs)
    # every window still names the block, so a citation lands on it
    assert {(d.metadata["blockId"], d.metadata["blockIndex"]) for d in docs} == {("b", 3)}
    assert [d.metadata["isBlock"] for d in docs] == [True, False]
    assert len({vs.deterministic_point_id(d.metadata, d.page_content) for d in docs}) == 2


def test_a_block_that_fits_is_not_windowed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_points("B", monkeypatch, window=vs._Window(vs._token_len(LONG) * 2))) == 1


def test_policy_a_ignores_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_points("A", monkeypatch, window=vs._Window(16))) == 21


def _heavy_count(texts: list[str]) -> list[int]:
    # Reads more tokens than cl100k does, as a WordPiece model does for Russian and code.
    return [len(t.encode("utf-8")) // 2 + 2 for t in texts]


RUSSIAN = " ".join(["Быстрая коричневая лисица перепрыгивает через ленивую собаку."] * 120)
CODE = "\n".join(f"def f{i}(a, b):\n    return a[{i}] + b['k{i}'] * (a ^ b) % 0x{i:x}" for i in range(150))


@pytest.mark.parametrize("text", [RUSSIAN, CODE, "x " * 30000], ids=["russian", "code", "oversized"])
@pytest.mark.parametrize("policy", ["B", "C"])
def test_no_window_exceeds_the_model_limit_by_the_models_own_count(
    policy: str, text: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = _points(policy, monkeypatch, text=text, window=vs._Window(128, _heavy_count))
    assert len(docs) > 1
    assert max(_heavy_count([d.page_content for d in docs])) <= 128
    assert "".join(d.page_content for d in docs) == vs.anchor_text_only(text)
    assert {d.metadata["blockId"] for d in docs} == {"b"}


@pytest.mark.asyncio
async def test_model_window_asks_the_server_only_for_texts_that_may_not_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []

    class Local:
        async def max_input_tokens(self) -> int:
            return 100

        def count_tokens(self, texts: list[str]) -> list[int]:
            asked.append(texts)
            return [999 for _ in texts]

    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    window = await vs._model_window(Local())
    assert window.limit == 100
    assert window.count(["short", "x" * 150]) == [7, 999]
    assert asked == [["x" * 150]]
    assert window.count(["short"]) == [7] and len(asked) == 1


@pytest.mark.asyncio
async def test_model_window_is_none_without_a_limit_and_known_under_policy_a(monkeypatch: pytest.MonkeyPatch) -> None:
    class NoLimit:
        async def max_input_tokens(self) -> None:
            return None

    class Local:
        async def max_input_tokens(self) -> int:
            return 512

        def count_tokens(self, texts: list[str]) -> list[int]:
            return [1 for _ in texts]

    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    assert await vs._model_window(NoLimit()) is None
    assert await vs._model_window(object()) is None
    # A repository's docs take B under any policy, so the window is known under A too.
    monkeypatch.setenv("EMBED_POINT_POLICY", "A")
    assert (await vs._model_window(Local())).limit == 512


def test_rows_group_five_to_a_point_per_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    grouped = vs._group_table_row_documents(_rows(24, tables=2))  # two 12-row tables
    assert [len(d.metadata["rowBlockIds"]) for d in grouped] == [5, 5, 2, 5, 5, 2]
    first = grouped[0]
    assert first.metadata["blockId"] == "r0" and first.metadata["blockIndex"] == 0
    assert first.page_content == "r0\nr1\nr2\nr3\nr4"
    assert vs._ROW_GROUP_META not in first.metadata


def test_a_single_row_keeps_its_plain_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    (only,) = vs._group_table_row_documents(_rows(1))
    assert "rowBlockIds" not in only.metadata and vs._ROW_GROUP_META not in only.metadata


def test_table_points_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    monkeypatch.setenv("EMBED_MAX_TABLE_POINTS", "2")
    assert len(vs._group_table_row_documents(_rows(24))) == 2


def test_a_table_never_has_more_groups_than_the_cap_and_every_row_is_listed_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    out = vs._group_table_row_documents(_rows(20001))
    assert len(out) <= 200
    assert [i for d in out for i in d.metadata["rowBlockIds"]] == [f"r{i}" for i in range(20001)]
    assert max(len(d.metadata["rowBlockIds"]) for d in out) == 101


def test_non_row_documents_split_runs_and_pass_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    summary = Document(page_content="s", metadata={"blockId": "t", "blockType": "table"})
    out = vs._group_table_row_documents([*_rows(2), summary, *_rows(2)])
    assert [d.page_content for d in out] == ["r0\nr1", "s", "r0\nr1"]


def test_a_group_longer_than_the_limit_is_cut_and_each_window_lists_only_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    rows = [
        Document(page_content=f"row {i} " + "word " * 30,
                 metadata={"blockId": f"r{i}", "blockIndex": i, "blockType": "table_row", **vs._row_group_meta(0)})
        for i in range(5)
    ]
    out = vs._group_table_row_documents(rows, vs._Window(60))
    assert len(out) > 1
    listed = [d.metadata.get("rowBlockIds", [d.metadata["blockId"]]) for d in out]
    assert all(len(ids) < 5 for ids in listed)
    assert {i for ids in listed for i in ids} == {f"r{i}" for i in range(5)}
    assert all(d.metadata["blockId"] == ids[0] for d, ids in zip(out, listed, strict=True))


def test_rows_of_two_tables_are_never_grouped_together(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    rows = [
        Document(page_content=f"t{t}r{i}",
                 metadata={"blockId": f"t{t}r{i}", "blockType": "table_row", **vs._row_group_meta(t)})
        for t in (0, 1) for i in range(3)
    ]
    out = vs._group_table_row_documents(rows)
    assert [d.metadata["rowBlockIds"] for d in out] == [["t0r0", "t0r1", "t0r2"], ["t1r0", "t1r1", "t1r2"]]


# ---- partial updates (reconciliation) under C -----------------------------------------------

class _Store:
    """A vector store that keeps points by id and deletes by blockId, as delete_blocks_by_ids asks."""

    def __init__(self) -> None:
        self.vs = _make_vectorstore_p1(supports_sparse=True)
        self.points: dict[str, Any] = {}
        db = self.vs.vector_db_service

        async def upsert(collection_name: str, points: list) -> None:
            self.points.update({p.id: p for p in points})

        async def delete(collection_name: str, flt: dict) -> None:
            gone = set(flt.get("blockId", []))
            self.points = {i: p for i, p in self.points.items() if p.payload["metadata"].get("blockId") not in gone}

        db.upsert_points = AsyncMock(side_effect=upsert)
        db.delete_points = AsyncMock(side_effect=delete)
        db.filter_collection = AsyncMock(side_effect=lambda **kw: kw["must"])
        self.vs.dense_embeddings.aembed_documents = AsyncMock(side_effect=lambda t: [[0.1] * 4 for _ in t])
        self.vs._compute_sparse_embeddings = AsyncMock(side_effect=lambda t: [None] * len(t))
        self.vs.get_embedding_model_instance = AsyncMock(return_value=False)
        self.vs.delete_embeddings = AsyncMock()
        self.vs._cleanup_orphaned_embeddings_if_needed = AsyncMock()
        self.vs._resync_membership_after_write = AsyncMock()

    def rows(self) -> dict[str, list[str]]:
        """Each row id to the texts of the row points that hold it."""
        held: dict[str, list[str]] = {}
        for p in self.points.values():
            m = p.payload["metadata"]
            if m.get("blockType") == "table_row":
                for row_id in m.get("rowBlockIds", [m["blockId"]]):
                    held.setdefault(row_id, []).append(p.payload["page_content"])
        return held


def _table(texts: dict[int, str], n: int = 7) -> tuple[BlocksContainer, list[Block]]:
    rows = [
        Block(index=i, type=BlockType.TABLE_ROW, format=DataFormat.JSON, parent_index=0, id=f"r{i}",
              data={"row_natural_language_text": texts.get(i, f"row {i}"), "row_number": i})
        for i in range(n)
    ]
    group = BlockGroup(index=0, type=GroupType.TABLE, data={"table_summary": "T"},
                       children=BlockGroupChildren.from_indices(block_indices=list(range(n))))
    return BlocksContainer(blocks=rows, block_groups=[group]), rows


async def _apply(store: _Store, container: BlocksContainer, changed: set[str] | None, deleted: set[str]) -> None:
    record = NS(id="rec", virtual_record_id="vr", block_containers=container, org_id="o")
    recon = None if changed is None else ReconciliationContext(blocks_to_index_ids=changed, block_ids_to_delete=deleted)
    await store.vs.apply(TransformContext.model_construct(record=record, reconciliation_context=recon))


@pytest.fixture
def policy_c(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")


async def _indexed_table(n: int = 7) -> _Store:
    store = _Store()
    await _apply(store, _table({}, n)[0], None, set())
    return store


@pytest.mark.asyncio
@pytest.mark.usefixtures("policy_c")
async def test_editing_the_first_row_keeps_a_point_for_every_other_row_of_its_group() -> None:
    store = await _indexed_table()
    container, _ = _table({0: "row 0 EDITED"})
    await _apply(store, container, {"r0"}, set())
    held = store.rows()
    assert sorted(held) == [f"r{i}" for i in range(7)]
    assert all(len(texts) == 1 for texts in held.values())
    assert any("row 0 EDITED" in t for t in held["r0"])


@pytest.mark.asyncio
@pytest.mark.usefixtures("policy_c")
async def test_editing_a_later_row_leaves_no_stale_text_and_no_duplicate() -> None:
    store = await _indexed_table()
    container, _ = _table({3: "row 3 EDITED"})
    await _apply(store, container, {"r3"}, set())
    held = store.rows()
    assert all(len(texts) == 1 for texts in held.values())
    assert all("row 3\n" not in t + "\n" and "row 3 EDITED" in t for t in held["r3"])
    assert not any(t == "row 3" or "\nrow 3\n" in f"\n{t}\n" for texts in held.values() for t in texts)


@pytest.mark.asyncio
@pytest.mark.usefixtures("policy_c")
async def test_deleting_a_row_leaves_no_point_listing_it_and_keeps_the_others() -> None:
    store = await _indexed_table()
    container, rows = _table({})
    container = BlocksContainer(blocks=[r for r in rows if r.id != "r3"], block_groups=container.block_groups)
    await _apply(store, container, set(), {"r3"})
    held = store.rows()
    assert "r3" not in held
    assert sorted(held) == sorted(f"r{i}" for i in range(7) if i != 3)
    assert all(len(texts) == 1 for texts in held.values())
    assert not any("row 3" in t.split("\n") for texts in held.values() for t in texts)


@pytest.mark.asyncio
@pytest.mark.usefixtures("policy_c")
async def test_deleting_the_first_row_of_a_group_replaces_the_whole_group() -> None:
    store = await _indexed_table()
    container, rows = _table({})
    container = BlocksContainer(blocks=[r for r in rows if r.id != "r0"], block_groups=container.block_groups)
    await _apply(store, container, set(), {"r0"})
    held = store.rows()
    assert sorted(held) == [f"r{i}" for i in range(1, 7)]
    assert all(len(texts) == 1 for texts in held.values())


def test_with_whole_tables_only_regroups_tables_that_changed() -> None:
    a = [Block(index=i, type=BlockType.TABLE_ROW, format=DataFormat.JSON, parent_index=p, id=f"{p}-{i}", data={})
         for p in (0, 1) for i in range(2)]
    assert vs._with_whole_tables(a, {"0-1"}, any_deleted=False) == {"0-0", "0-1"}
    assert vs._with_whole_tables(a, set(), any_deleted=True) == {b.id for b in a}
    assert vs._with_whole_tables(a, set(), any_deleted=False) == set()


@pytest.mark.asyncio
@pytest.mark.usefixtures("policy_c")
async def test_rows_of_two_sql_tables_are_indexed_in_separate_groups() -> None:
    store = _Store()
    blocks = []
    for table in (0, 1):
        for i in range(3):
            b = Block(index=table * 3 + i, type=BlockType.TABLE_ROW, format=DataFormat.JSON, parent_index=table,
                      id=f"s{table}_{i}", data={"row_natural_language_text": f"t{table} row {i}"})
            b.sub_type = "sql_table"
            blocks.append(b)
    await store.vs.index_documents(BlocksContainer(blocks=blocks, block_groups=[]), "o", "rec", "vr")
    groups = sorted(p.payload["metadata"].get("rowBlockIds", []) for p in store.points.values())
    assert groups == [["s0_0", "s0_1", "s0_2"], ["s1_0", "s1_1", "s1_2"]]


@pytest.fixture
def tokenize_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vs, "_tokenize_unavailable", False)


def _status_error(status: int) -> Exception:
    import httpx
    import openai

    request = httpx.Request("POST", "http://x/v1/tokenize")
    return openai.APIStatusError("no", response=httpx.Response(status, request=request), body=None)


@pytest.mark.parametrize("status", [404, 405])
@pytest.mark.usefixtures("tokenize_state")
def test_a_server_without_tokenize_switches_the_process_to_scaled_cl100k_for_good(
    status: int, caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[int] = []

    def ask(texts: list[str]) -> list[int]:
        calls.append(len(texts))
        raise _status_error(status)

    text = "word " * 400
    with caplog.at_level("WARNING"):
        first = vs._server_counts(ask, [text])
        second = vs._server_counts(ask, [text])
    assert first == second
    assert first[0] >= int(vs._token_len(text) * vs._WORST_CASE_TOKEN_RATIO)
    assert calls == [1]  # asked once; the process then stays on the fallback
    assert sum("no token counting" in r.message for r in caplog.records) == 1


@pytest.mark.usefixtures("tokenize_state")
def test_a_transient_server_error_falls_back_for_that_call_only() -> None:
    answers: list[object] = [_status_error(500), [42]]

    def ask(texts: list[str]) -> list[int]:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    text = "word " * 400
    assert vs._server_counts(ask, [text])[0] >= vs._token_len(text) * 2  # scaled fallback
    assert vs._server_counts(ask, [text]) == [42]  # back to exact counts
    assert not vs._tokenize_unavailable


@pytest.mark.asyncio
@pytest.mark.usefixtures("tokenize_state")
async def test_a_window_with_no_tokenize_still_fits_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    import openai

    class Old:
        async def max_input_tokens(self) -> int:
            return 128

        def count_tokens(self, texts: list[str]) -> list[int]:
            raise openai.APIStatusError(
                "no", response=httpx.Response(404, request=httpx.Request("POST", "http://x")), body=None,
            )

    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    window = await vs._model_window(Old())
    docs = _points("C", monkeypatch, text=RUSSIAN, window=window)
    assert len(docs) > 1
    assert max(_heavy_count([d.page_content for d in docs])) <= 128


def _recording_window(limit: int = 1000) -> "tuple[vs._Window, list[int]]":
    calls: list[int] = []

    def count(texts: list[str]) -> list[int]:
        calls.append(len(texts))
        return [len(t.split()) for t in texts]

    return vs._Window(limit, count), calls


def test_a_table_asks_the_server_once_for_all_its_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    window, calls = _recording_window()
    out = vs._group_table_row_documents(_rows(1000), window)
    assert len(out) == 200
    assert calls == [200]


def test_a_group_that_must_be_cut_costs_one_request_per_attempt_not_per_piece(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    window, calls = _recording_window(limit=8)
    rows = [
        Document(page_content=" ".join(["w"] * 30), metadata={"blockId": f"r{i}", "blockType": "table_row", **vs._row_group_meta(0)})
        for i in range(5)
    ]
    out = vs._group_table_row_documents(rows, window)
    assert len(out) > 1
    assert len(calls) <= 1 + vs._MAX_SPLIT_ATTEMPTS + 1


def test_blocks_of_a_record_are_counted_in_one_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "B")
    window, calls = _recording_window()
    blocks = [NS(id=f"b{i}", index=i, data=f"block {i} " + "word " * 20) for i in range(50)]
    docs = vs._build_text_documents(blocks, "v", "o", "en", window)
    assert len(docs) == 50
    assert calls == [50]


@pytest.mark.asyncio
@pytest.mark.usefixtures("policy_c")
async def test_counting_tokens_does_not_block_the_event_loop() -> None:
    import asyncio
    import time

    store = _Store()

    def slow_count(texts: list[str]) -> list[int]:
        time.sleep(0.4)  # a blocking request to the embedding server
        return [1 for _ in texts]

    store.vs.model_window = vs._Window(512, slow_count)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(ticker())
    await store.vs.index_documents(_table({}, 12)[0], "o", "rec", "vr")
    task.cancel()
    assert ticks >= 20  # the loop kept turning during the 0.4 s of counting
    assert store.rows()


@pytest.mark.usefixtures("tokenize_state")
def test_five_thousand_texts_go_out_in_three_requests_within_the_servers_limits() -> None:
    from app.config.constants.ai_models import TOKENIZE_MAX_CHARS, TOKENIZE_MAX_ITEMS

    sent: list[list[str]] = []

    def ask(texts: list[str]) -> list[int]:
        assert len(texts) <= TOKENIZE_MAX_ITEMS and sum(map(len, texts)) <= TOKENIZE_MAX_CHARS
        sent.append(texts)
        return [7 for _ in texts]

    texts = [f"row {i}" for i in range(5000)]
    assert vs._server_counts(ask, texts) == [7] * 5000
    assert [len(c) for c in sent] == [2048, 2048, 904]


@pytest.mark.usefixtures("tokenize_state")
def test_a_request_near_the_character_limit_is_split_in_two() -> None:
    from app.config.constants.ai_models import TOKENIZE_MAX_CHARS

    sent: list[int] = []

    def ask(texts: list[str]) -> list[int]:
        sent.append(sum(map(len, texts)))
        return [1 for _ in texts]

    half = TOKENIZE_MAX_CHARS // 2
    assert vs._server_counts(ask, ["a" * half, "b" * (half + 1)]) == [1, 1]
    assert len(sent) == 2 and max(sent) <= TOKENIZE_MAX_CHARS


@pytest.mark.usefixtures("tokenize_state")
def test_a_413_is_logged_as_an_error_and_split_smaller_without_falling_back(caplog: pytest.LogCaptureFixture) -> None:
    def ask(texts: list[str]) -> list[int]:
        if len(texts) > 2:
            raise _status_error(413)
        return [9 for _ in texts]

    with caplog.at_level("ERROR"):
        assert vs._server_counts(ask, ["a", "b", "c", "d", "e"]) == [9] * 5
    assert any("too large" in r.message for r in caplog.records)
    assert not vs._tokenize_unavailable


class _PromptedModel:
    """A local model that reads a 20-token prompt in front of every input, limit 100."""

    prompt_tokens = 20

    async def max_input_tokens(self) -> int:
        return 100

    def count_tokens(self, texts: list[str]) -> list[int]:
        return [len(t) + self.prompt_tokens + 2 for t in texts]


@pytest.mark.asyncio
@pytest.mark.usefixtures("tokenize_state")
async def test_a_near_limit_block_is_cut_when_the_models_prompt_takes_room(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "B")
    window = await vs._model_window(_PromptedModel())
    text = "x" * 85  # 85 + 2 < 100, but 85 + 20 prompt + 2 does not fit
    docs = _points("B", monkeypatch, text=text, window=window)
    assert len(docs) > 1
    assert max(_PromptedModel().count_tokens([d.page_content for d in docs])) <= 100


@pytest.mark.asyncio
async def test_a_model_without_a_prompt_keeps_its_near_limit_block_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    class Plain(_PromptedModel):
        prompt_tokens = 0

    monkeypatch.setenv("EMBED_POINT_POLICY", "B")
    window = await vs._model_window(Plain())
    assert len(_points("B", monkeypatch, text="x" * 85, window=window)) == 1


@pytest.mark.usefixtures("tokenize_state")
def test_the_fallback_count_includes_the_prompt_overhead() -> None:
    def ask(texts: list[str]) -> list[int]:
        raise _status_error(404)

    assert vs._server_counts(ask, ["word " * 100], 20)[0] == vs._server_counts(ask, ["word " * 100])[0] + 20


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "prompt"), [(100, 100), (100, 120), (100, 90)])
async def test_a_prompt_that_leaves_no_room_for_text_is_a_configuration_error(
    limit: int, prompt: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.exceptions.indexing_exceptions import EmbeddingNotConfiguredError

    class Crowded(_PromptedModel):
        model = "crowded-model"
        prompt_tokens = prompt

        async def max_input_tokens(self) -> int:
            return limit

    monkeypatch.setenv("EMBED_POINT_POLICY", "C")
    with pytest.raises(EmbeddingNotConfiguredError) as err:
        await vs._model_window(Crowded())
    assert "crowded-model" in str(err.value) and str(limit) in str(err.value) and str(prompt) in str(err.value)


def test_the_splitter_raises_instead_of_returning_pieces_the_model_would_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.exceptions.indexing_exceptions import ChunkingError, IndexingError

    def never_fits(texts: list[str]) -> list[int]:
        return [10_000 for _ in texts]

    with pytest.raises(ChunkingError) as err:
        vs._split_to_token_ceiling("word " * 200, 100, never_fits)
    assert isinstance(err.value, IndexingError)  # index_documents reports it as an indexing failure


@pytest.mark.asyncio
@pytest.mark.usefixtures("policy_c")
async def test_a_record_whose_text_cannot_be_cut_to_fit_fails_to_index() -> None:
    from app.exceptions.indexing_exceptions import IndexingError

    store = _Store()
    store.vs.model_window = vs._Window(100, lambda texts: [10_000 for _ in texts])
    container = BlocksContainer(
        blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="word " * 200)], block_groups=[],
    )
    with pytest.raises(IndexingError):
        await store.vs.index_documents(container, "o", "rec", "vr")
    assert not store.points


# Policy W: at most EMBED_SENTENCE_POINTS_PER_BLOCK sentence points a block.

FRAGMENTS = " ".join(f"Item {i}." for i in range(120))


def test_w_packs_the_sentences_of_a_block_with_many_into_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "10")
    docs = _points("W", monkeypatch, text=FRAGMENTS)
    windows, block = docs[:-1], docs[-1]
    assert block.page_content == FRAGMENTS and block.metadata["isBlock"] is True
    assert all(d.metadata["isBlock"] is False and d.metadata["blockId"] == "b" for d in windows)
    assert len(windows) <= 10
    # every sentence lands whole in exactly one window, in order, and the windows are about equal
    assert " ".join(d.page_content for d in windows) == FRAGMENTS
    sizes = [len(d.page_content) for d in windows]
    assert max(sizes) <= 2 * min(sizes)


def test_w_keeps_a_point_per_sentence_within_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "20")
    assert [(d.page_content, d.metadata) for d in _points("W", monkeypatch)] == [
        (d.page_content, d.metadata) for d in _points("A", monkeypatch)
    ]


@pytest.mark.parametrize("budget", [1, 2, 3, 7, 50, 119, 120])
def test_w_never_exceeds_the_budget_and_loses_no_text(budget: int) -> None:
    sentences = [f"s{i}" + "x" * (i % 13) + "." for i in range(120)]
    windows = vs._sentence_windows(sentences, budget)
    assert len(windows) <= budget
    assert " ".join(windows) == " ".join(sentences)


def test_w_writes_no_window_when_the_budget_is_one(monkeypatch: pytest.MonkeyPatch) -> None:
    # One window is the whole block again; the block point already holds it.
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "1")
    assert [d.page_content for d in _points("W", monkeypatch)] == [LONG]


def test_w_leaves_short_blocks_and_their_payload_as_a_does(monkeypatch: pytest.MonkeyPatch) -> None:
    short = "One sentence here. And another one."
    assert [(d.page_content, d.metadata) for d in _points("W", monkeypatch, text=short)] == [
        (d.page_content, d.metadata) for d in _points("A", monkeypatch, text=short)
    ]


def test_w_window_ids_are_distinct_and_stable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "10")
    ids = [vs.deterministic_point_id(d.metadata, d.page_content) for d in _points("W", monkeypatch, text=FRAGMENTS)]
    assert len(set(ids)) == len(ids)
    assert ids == [vs.deterministic_point_id(d.metadata, d.page_content)
                   for d in _points("W", monkeypatch, text=FRAGMENTS)]


def test_w_ignores_the_model_window_and_rows_stay_one_per_point(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "10")
    assert _points("W", monkeypatch, text=FRAGMENTS, window=vs._Window(16)) == _points("W", monkeypatch, text=FRAGMENTS)
    assert vs._row_group_meta(1) == {}


@pytest.mark.asyncio
async def test_model_window_is_known_under_policy_w(monkeypatch: pytest.MonkeyPatch) -> None:
    class Local:
        async def max_input_tokens(self) -> int:
            return 512

        def count_tokens(self, texts: list[str]) -> list[int]:
            return [1 for _ in texts]

    monkeypatch.setenv("EMBED_POINT_POLICY", "W")
    assert (await vs._model_window(Local())).limit == 512


def test_embed_key_of_other_policies_ignores_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment that never sets W keeps its key, so an interrupted run resumes across this change."""
    store = _make_vectorstore_p1()
    for policy in ("A", "B", "C"):
        monkeypatch.setenv("EMBED_POINT_POLICY", policy)
        monkeypatch.delenv("EMBED_SENTENCE_POINTS_PER_BLOCK", raising=False)
        before = store._embed_key()
        monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "9")
        assert store._embed_key() == before


def test_embed_key_changes_with_the_policy_and_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Points of another policy or budget are never resumed as this run's own."""
    store = _make_vectorstore_p1()
    monkeypatch.setenv("EMBED_POINT_POLICY", "A")
    a = store._embed_key()
    monkeypatch.setenv("EMBED_POINT_POLICY", "W")
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "32")
    w32 = store._embed_key()
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "64")
    assert len({a, w32, store._embed_key()}) == 3


@pytest.mark.parametrize("raw", ["0", "-5", "lots"])
def test_a_bad_budget_falls_back_to_a_usable_one(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", raw)
    assert vs._sentence_points_per_block() >= 1


def _text_blocks(texts: list[str]) -> BlocksContainer:
    return BlocksContainer(blocks=[
        Block(index=i, type=BlockType.TEXT, format=DataFormat.TXT, id=f"t{i}", data=t) for i, t in enumerate(texts)
    ])


def _texts_by_block(store: _Store) -> dict[str, list[str]]:
    held: dict[str, list[str]] = {}
    for p in store.points.values():
        held.setdefault(p.payload["metadata"]["blockId"], []).append(p.payload["page_content"])
    return held


@pytest.mark.asyncio
async def test_switching_a_to_w_replaces_an_edited_blocks_sentence_points_and_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An update after the switch writes W points for the blocks it re-embeds and leaves no A sentence point
    of those blocks behind; untouched blocks keep their A points until the record is indexed again."""
    monkeypatch.setenv("EMBED_POINT_POLICY", "A")
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "10")
    # The splitter cuts FRAGMENTS' first piece to "Item ", which the filter would drop; the count below is A's own.
    monkeypatch.setenv("EMBED_SENTENCE_MIN_ALNUM", "0")
    store = _Store()
    await _apply(store, _text_blocks([FRAGMENTS, FRAGMENTS + " Other."]), None, set())
    before = _texts_by_block(store)
    assert len(before["t0"]) == 121

    monkeypatch.setenv("EMBED_POINT_POLICY", "W")
    edited = FRAGMENTS + " Edited."
    await _apply(store, _text_blocks([edited, FRAGMENTS + " Other."]), {"t0"}, set())
    after = _texts_by_block(store)
    expected = [d.page_content for d in _points("W", monkeypatch, text=edited)]
    assert len(expected) <= 11
    assert sorted(after["t0"]) == sorted(expected)
    assert sorted(after["t1"]) == sorted(before["t1"])


# Sentence points with too few letters and digits (EMBED_SENTENCE_MIN_ALNUM).

CODE = "\n".join(
    f"/**\n * Load page {i} of the customer export and retry when the server answers late.\n */\n"
    f"try {{\n  fetchPage(client, {i});\n}} catch (err) {{\n  retryLater(err);\n}}"
    for i in range(6)
)


def _sentence_texts(docs: list[Document]) -> list[str]:
    return [d.page_content for d in docs if d.metadata["isBlock"] is False]


@pytest.mark.parametrize("policy", [None, "W"])
def test_sentence_points_without_words_are_not_written(monkeypatch: pytest.MonkeyPatch, policy: str | None) -> None:
    monkeypatch.delenv("EMBED_SENTENCE_MIN_ALNUM", raising=False)
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "64")
    docs = _points(policy, monkeypatch, text=CODE)
    kept = _sentence_texts(docs)
    assert kept and all(sum(c.isalnum() for c in t) >= 5 for t in kept)
    assert any("customer export" in t for t in kept)
    # the block point still holds every character
    assert docs[-1].page_content == CODE and docs[-1].metadata["isBlock"] is True


def test_the_filter_drops_what_the_splitter_cut_from_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_SENTENCE_MIN_ALNUM", "0")
    unfiltered = _sentence_texts(_points(None, monkeypatch, text=CODE))
    monkeypatch.delenv("EMBED_SENTENCE_MIN_ALNUM")
    filtered = _sentence_texts(_points(None, monkeypatch, text=CODE))
    dropped = [t for t in unfiltered if t not in filtered]
    assert dropped and all(sum(c.isalnum() for c in t) < 5 for t in dropped)
    assert filtered == [t for t in unfiltered if t not in dropped]


def test_prose_keeps_every_sentence_point(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBED_SENTENCE_MIN_ALNUM", raising=False)
    with_filter = _points(None, monkeypatch)
    monkeypatch.setenv("EMBED_SENTENCE_MIN_ALNUM", "0")
    assert [(d.page_content, d.metadata) for d in with_filter] == [
        (d.page_content, d.metadata) for d in _points(None, monkeypatch)
    ]


@pytest.mark.parametrize("raw, expected", [("", 5), ("lots", 5), ("-3", 0), ("0", 0), ("12", 12)])
def test_min_alnum_setting(monkeypatch: pytest.MonkeyPatch, raw: str, expected: int) -> None:
    monkeypatch.setenv("EMBED_SENTENCE_MIN_ALNUM", raw)
    assert vs._min_alnum_for_sentence_point() == expected


@pytest.mark.parametrize("text, at_least, expected", [
    ("}", 5, False), ("try {", 5, False), ("else:", 5, False), ("| --- |", 5, False),
    ("Call 911.", 5, True), ("我们今天开会。", 5, True), ("", 0, True), ("}", 1, False),
])
def test_has_alnum(text: str, at_least: int, expected: bool) -> None:
    assert vs._has_alnum(text, at_least) is expected


# ── Code text blocks (a diff or fenced snippet) and the sentence cap ──

def _diff(lines: int) -> str:
    return "@@ -1,%d +1,%d @@\n" % (lines, lines) + "\n".join(
        f"{'+-'[i % 2]}    value_{i} = compute_record(row_{i}, index={i})" for i in range(lines)
    )


def _code_block(text: str) -> NS:
    return NS(id="c", index=7, data=text, sub_type=BlockSubType.CODE, format=DataFormat.CODE)


@pytest.mark.parametrize("policy", ["A", "W"])
def test_a_long_code_block_is_packed_by_line_not_split_per_line(policy: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", policy)
    text = _diff(400)
    assert not vs._exceeds_token_ceiling(text, vs._embed_token_ceiling())  # the sentence path, not the oversized one
    packed: Counter = Counter()
    docs = vs._build_text_documents([_code_block(text)], "v", "o", "en", None, {7: "File change: src/app.py"}, packed)
    # 256 cl100k tokens: a 512-token piece is over the default local model's 512-token window and is cut there.
    # Whole lines: every piece but the last is filled to within one line of its room.
    costs = [vs._token_len(line) + 1 for line in text.split("\n")]
    room = 256 - vs._token_len("File change: src/app.py") - 1
    assert len(docs) <= math.ceil(sum(costs) / (room - max(costs))) + 1
    assert all(vs._token_len(d.page_content) <= 256 for d in docs)
    assert all(d.page_content.startswith("File change: src/app.py\n") for d in docs)
    assert all(d.metadata["blockId"] == "c" and d.metadata["isBlock"] is False for d in docs)
    assert packed == {"code": 1}


def test_every_line_of_a_code_block_is_in_some_point(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    text = _diff(400)
    docs = vs._build_text_documents([_code_block(text)], "v", "o", "en")
    lines = {line for d in docs for line in d.page_content.split("\n")}
    assert [line for line in text.split("\n") if line.strip() and line not in lines] == []


def test_a_short_code_block_is_one_whole_point(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    docs = vs._build_text_documents([_code_block("x = 1\ny = 2")], "v", "o", "en", None, {7: "readme.md"})
    assert [(d.page_content, d.metadata["isBlock"]) for d in docs] == [("readme.md\nx = 1\ny = 2", True)]


def test_prose_still_gets_sentence_points_and_nothing_is_packed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    packed: Counter = Counter()
    docs = vs._build_text_documents([NS(id="b", index=3, data=LONG)], "v", "o", "en", None, None, packed)
    assert len(docs) == 21 and sum(d.metadata["isBlock"] for d in docs) == 1
    assert not packed


@pytest.mark.parametrize("cap, expected", [(None, 256), ("10", 10)])
def test_a_block_with_more_sentences_than_the_cap_is_packed_and_keeps_its_text(
    cap: str | None, expected: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    if cap is None:
        monkeypatch.delenv("EMBED_SENTENCE_POINTS_CAP", raising=False)
    else:
        monkeypatch.setenv("EMBED_SENTENCE_POINTS_CAP", cap)
    sentences = [f"Item {i} ok." for i in range(1000)]
    text = " ".join(sentences)
    assert not vs._exceeds_token_ceiling(text, vs._embed_token_ceiling())
    packed: Counter = Counter()
    docs = vs._build_text_documents([NS(id="b", index=3, data=text)], "v", "o", "en", None, None, packed)
    parts = [d for d in docs if not d.metadata["isBlock"]]
    assert 1 < len(parts) <= expected
    assert " ".join(d.page_content for d in parts) == text
    assert packed == {"sentences": 1}


def test_the_heading_is_the_file_change_path_else_a_group_name_else_the_record() -> None:
    from app.models.blocks import FileChangeMetadata, GroupSubType

    groups = [
        BlockGroup(index=0, name="block for file a.py", type=GroupType.FULL_CODE_PATCH,
                   sub_type=GroupSubType.PR_FILE_CHANGE, file_change_metadata=FileChangeMetadata(path="a.py")),
        BlockGroup(index=1, parent_index=0, type=GroupType.CODE),
        BlockGroup(index=2, name="Setup", type=GroupType.TEXT_SECTION),
        BlockGroup(index=3, parent_index=2, type=GroupType.CODE),
    ]
    blocks = [
        NS(index=0, parent_index=1, sub_type=BlockSubType.CODE, format=DataFormat.CODE),
        NS(index=1, parent_index=3, sub_type=BlockSubType.CODE, format=DataFormat.CODE),
        NS(index=2, parent_index=None, sub_type=BlockSubType.CODE, format=DataFormat.CODE),
        NS(index=3, parent_index=2, sub_type=BlockSubType.PARAGRAPH, format=DataFormat.MARKDOWN),
    ]
    assert vs.code_text_headings(blocks, groups, "README.md — docs/README.md") == {
        0: "File change: a.py", 1: "Setup", 2: "README.md — docs/README.md",
    }


# ── A repository file read as its own lines (#7071's route) ──

# Short lines with no URL: every line fits a piece whole (so the bound and the line check hold), and no link target is
# dropped from the embedded text (anchor_text_only).
_LOCALE_JSON = "{\n" + "\n".join(
    f'  "settings.section_{i}.label": "Value number {i} for the settings page",' for i in range(300)
) + "\n}\n"
_LOCALE_HEADING = "en-US.json — frontend/lib/i18n/locales/en-US.json"


@pytest.fixture
def lines_route_knobs(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """The knobs a point count depends on, pinned so a developer's shell cannot change it."""
    for name, value in {"EMBED_POINT_POLICY": "A", "EMBED_SENTENCE_MIN_ALNUM": "5", "EMBED_SENTENCE_MIN_WORDS": "100",
                        "EMBED_SENTENCE_POINTS_CAP": "256", "PIPESHUB_EMBED_TOKEN_LIMIT": "8191"}.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def _lines_route_documents(data_format: DataFormat) -> tuple[list, list[Document]]:
    from app.modules.parsers.text.plain_text_parser import plain_text_to_blocks

    blocks = plain_text_to_blocks(_LOCALE_JSON, data_format).blocks
    for block in blocks:
        block.id = f"b{block.index}"
    headings = vs.code_text_headings(blocks, [], _LOCALE_HEADING)
    return blocks, vs._build_text_documents(blocks, "v", "o", "en", None, headings)


@pytest.mark.parametrize("policy", ["A", "W"])
def test_a_repository_data_file_read_as_lines_is_packed_by_line_not_a_point_per_line(
    policy: str, lines_route_knobs: pytest.MonkeyPatch,
) -> None:
    lines_route_knobs.setenv("EMBED_POINT_POLICY", policy)
    blocks, docs = _lines_route_documents(DataFormat.CODE)

    assert len(blocks) > 1
    room = 256 - vs._token_len(_LOCALE_HEADING) - 1
    bound = 0
    for block in blocks:
        costs = [vs._token_len(line) + 1 for line in block.data.split("\n")]
        bound += math.ceil(sum(costs) / (room - max(costs))) + 1
    assert len(docs) <= bound
    assert all(d.page_content.startswith(_LOCALE_HEADING + "\n") for d in docs)
    assert all(vs._token_len(d.page_content) <= 256 for d in docs)
    lines = {line for d in docs for line in d.page_content.split("\n")}
    assert [line for line in _LOCALE_JSON.split("\n") if line.strip() and line not in lines] == []


def test_a_repository_data_file_read_as_lines_has_a_tenth_of_the_points_it_had_as_prose(
    lines_route_knobs: pytest.MonkeyPatch,
) -> None:
    _, as_prose = _lines_route_documents(DataFormat.TXT)
    _, as_lines = _lines_route_documents(DataFormat.CODE)

    assert len(as_prose) > 300  # the defect: a sentence point per line, plus each block's own point
    assert len(as_lines) * 10 < len(as_prose)


_MARKUP_LINES = {
    "index.html": "\n".join(f'  <li class="item">Release note number {i} for the settings page</li>' for i in range(300)),
    "LICENSE": "\n".join(f"Clause {i}: the licensee may copy and share this work freely" for i in range(300)),
    "deploy.sh": "\n".join(f'echo "deploying service number {i} to the staging cluster"' for i in range(300)),
}


@pytest.mark.parametrize("name", sorted(_MARKUP_LINES))
def test_markup_and_scripts_read_as_lines_keep_a_sentence_point_per_line(
    name: str, lines_route_knobs: pytest.MonkeyPatch,
) -> None:
    """Exact lookups of an HTML, licence or script line found it by its own point; packing cost them 26 points of hit@1."""
    from app.modules.parsers.text.plain_text_parser import plain_text_to_blocks
    from app.modules.parsers.text.source_text import packs_source_lines

    text = _MARKUP_LINES[name]
    blocks = plain_text_to_blocks(text, DataFormat.CODE if packs_source_lines(name) else DataFormat.TXT).blocks
    for block in blocks:
        block.id = f"b{block.index}"
    docs = vs._build_text_documents(blocks, "v", "o", "en", None, vs.code_text_headings(blocks, [], name))

    assert {b.format for b in blocks} == {DataFormat.TXT}
    sentences = {d.page_content.strip() for d in docs if not d.metadata["isBlock"]}
    assert all(line.strip() in sentences for line in text.split("\n"))


def _github_file_change(diff: str) -> BlockGroup:
    from app.models.blocks import FileChangeMetadata, GroupSubType
    from app.utils.markdown_code import fenced_code

    # The shape github_teams/comments.py gives a pull request's changed file.
    return BlockGroup(
        index=0, name="File change: src/app.py", type=GroupType.TEXT_SECTION, format=DataFormat.MARKDOWN,
        sub_type=GroupSubType.PR_FILE_CHANGE, requires_processing=True,
        data="\n\n".join(["[modified file]", f"Diff:\n{fenced_code(diff, 'diff')}"]),
        file_change_metadata=FileChangeMetadata(path="src/app.py", status="modified"),
    )


def _gitlab_file_change(diff: str) -> BlockGroup:
    from app.models.blocks import FileChangeMetadata, GroupSubType
    from app.utils.markdown_code import fenced_code

    # The shape gitlab/comments.py gives a merge request's changed file.
    return BlockGroup(
        index=0, name="block for file src/app.py", type=GroupType.FULL_CODE_PATCH, format=DataFormat.MARKDOWN,
        sub_type=GroupSubType.PR_FILE_CHANGE, requires_processing=True,
        data="\n\n".join(["Existing file", f"Diff content\n\n{fenced_code(diff, 'diff')}"]),
        file_change_metadata=FileChangeMetadata(path="src/app.py", status="modified"),
    )


@pytest.mark.parametrize("build", [_github_file_change, _gitlab_file_change], ids=["github", "gitlab"])
async def test_a_pull_request_file_change_is_a_few_points_end_to_end(
    build: Callable[[str], BlockGroup], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    from app.events.processor import Processor

    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    diff = _diff(400)
    processor = Processor.__new__(Processor)
    processor.logger, processor.config_service, processor.parsers = logging.getLogger("test"), None, {}
    container = await processor._process_blockgroups(
        BlocksContainer(blocks=[], block_groups=[build(diff)]), "record", allow_remote_fetch=False,
    )
    text_blocks = [b for b in container.blocks if b.type == BlockType.TEXT]
    headings = vs.code_text_headings(text_blocks, container.block_groups, "")
    docs = vs._process_text_blocks(text_blocks, "v", "o", None, headings)
    code = [d for d in docs if d.page_content.startswith("File change: src/app.py\n")]
    assert code and len(docs) <= math.ceil(vs._token_len(diff) / 256) + 5
    assert all(vs._token_len(d.page_content) <= 256 for d in code)
    lines = {line for d in code for line in d.page_content.split("\n")}
    assert all(line in lines for line in diff.split("\n"))


def test_a_long_heading_is_cut_so_no_piece_outgrows_its_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    heading = "File change: " + "/".join(f"directory_{i}" for i in range(200))
    assert vs._token_len(heading) > 256
    docs = vs._build_text_documents([_code_block(_diff(400))], "v", "o", "en", None, {7: heading})
    assert all(vs._token_len(d.page_content) <= 256 for d in docs)
    assert all(d.page_content.startswith("File change: directory_0/") for d in docs)
    assert len(docs) < 60


async def test_a_diff_re_embedded_by_a_partial_update_keeps_its_file_change_heading() -> None:
    from app.models.blocks import FileChangeMetadata, GroupSubType

    groups = [
        BlockGroup(index=0, id="g0", name="File change: src/app.py", type=GroupType.TEXT_SECTION,
                   sub_type=GroupSubType.PR_FILE_CHANGE, file_change_metadata=FileChangeMetadata(path="src/app.py")),
        BlockGroup(index=1, id="g1", parent_index=0, type=GroupType.CODE),
    ]
    code = Block(index=0, id="c0", parent_index=1, type=BlockType.TEXT, sub_type=BlockSubType.CODE,
                 format=DataFormat.CODE, data=_diff(100))
    store = _Store()
    # Only the changed block reaches index_documents; its groups are left out of that container.
    await _apply(store, BlocksContainer(blocks=[code], block_groups=groups), {"c0"}, set())
    texts = [p.payload["page_content"] for p in store.points.values() if p.payload["metadata"].get("blockId") == "c0"]
    assert texts and all(t.startswith("File change: src/app.py\n") for t in texts)


@pytest.mark.parametrize("limit", ["128", "24"])
def test_code_pieces_fit_a_lower_configured_embedding_limit(limit: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    monkeypatch.setenv("PIPESHUB_EMBED_TOKEN_LIMIT", limit)
    text = _diff(400)
    docs = vs._build_text_documents([_code_block(text)], "v", "o", "en", None, {7: "File change: " + "a/" * 80 + "x.py"})
    assert all(vs._token_len(d.page_content) <= int(limit) for d in docs)
    lines = {line for d in docs for line in d.page_content.split("\n")}
    assert all(line in lines for line in text.split("\n"))


def test_a_store_whose_client_was_never_built_is_classified_without_a_limit() -> None:
    """``embedding_rate_limit`` has a class default, so a store that never built a client (or was made without ``__init__``)
    classifies as unlimited instead of raising AttributeError."""
    from app.modules.transformers.vectorstore import VectorStore

    store = object.__new__(VectorStore)
    store.embedding_provider, store.embedding_endpoint = "openAICompatible", "http://10.0.0.5:8000/v1"
    assert store._is_local_cpu_embedding() is True


def _repo_record(name: str, path: str, connector: str = "LOCAL REPOSITORY", record_type: str = "FILE") -> NS:
    return NS(connector_name=NS(value=connector), record_type=NS(value=record_type), record_name=name,
              external_record_id=path, semantic_metadata=None, block_containers=None)


async def _index_text(store: "_Store", record: NS, *, is_reconciliation: bool = False) -> None:
    container = BlocksContainer(blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, id="b0", data=LONG)],
                                block_groups=[])
    await store.vs.index_documents(container, "o", "rec", "vr", record=record, is_reconciliation=is_reconciliation)


@pytest.mark.asyncio
async def test_a_repo_doc_file_is_one_point_a_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    store = _Store()
    await _index_text(store, _repo_record("README.rst", "README.rst"))
    assert [p.payload["page_content"] for p in store.points.values()] == [LONG]


@pytest.mark.asyncio
async def test_a_repo_doc_file_is_cut_to_the_local_models_window_under_policy_a(monkeypatch: pytest.MonkeyPatch) -> None:
    class Local:
        async def max_input_tokens(self) -> int:
            return 64

        def count_tokens(self, texts: list[str]) -> list[int]:
            return [len(t) // 4 for t in texts]

    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    store = _Store()
    store.vs.model_window = await vs._model_window(Local())
    await _index_text(store, _repo_record("README.rst", "README.rst"))
    pieces = [p.payload["page_content"] for p in store.points.values()]
    assert len(pieces) > 1 and all(len(p) // 4 <= 64 for p in pieces)


@pytest.mark.asyncio
async def test_other_connectors_keep_sentence_points(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBED_POINT_POLICY", raising=False)
    store = _Store()
    await _index_text(store, _repo_record("README.rst", "README.rst", connector="DRIVE"))
    assert len(store.points) > 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "path"), [
    ("django.po", "django/conf/locale/de/LC_MESSAGES/django.po"),
    ("django.mo", "django.mo"),
    ("Helvetica.afm", "fonts/Helvetica.afm"),
    ("formats.py.txt", "django/conf/locale/de/formats.txt"),
])
async def test_repo_catalogs_and_font_metrics_get_no_points(name: str, path: str) -> None:
    store = _Store()
    await _index_text(store, _repo_record(name, path))
    assert store.points == {}


@pytest.mark.asyncio
async def test_a_reindexed_catalog_loses_the_points_an_earlier_index_wrote() -> None:
    store = _Store()
    old = _repo_record("django.po", "locale/django.po", connector="DRIVE")
    await _index_text(store, old)
    assert store.points
    await _index_text(store, _repo_record("django.po", "locale/django.po"), is_reconciliation=True)
    assert store.points == {}


_NO_DOCUMENTS = "No documents to embed after filtering by block type"


def _levels_of_no_documents(store: "_Store") -> list[str]:
    log = store.vs.logger
    return [level for level in ("info", "warning")
            for call in getattr(log, level).call_args_list if call.args and call.args[0] == _NO_DOCUMENTS]


@pytest.mark.asyncio
async def test_a_repo_catalog_without_points_is_logged_at_info() -> None:
    store = _Store()
    await _index_text(store, _repo_record("django.po", "django/conf/locale/de/LC_MESSAGES/django.po"))
    assert store.points == {}
    assert _levels_of_no_documents(store) == ["info"]


@pytest.mark.asyncio
async def test_a_repo_catalog_that_also_lost_a_table_keeps_the_warning() -> None:
    store = _Store()
    container = BlocksContainer(blocks=[
        Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, id="b0", data=LONG),
        Block(index=1, type=BlockType.TABLE, format=DataFormat.JSON, id="t1", data={"table_summary": ""}),
    ], block_groups=[])
    await store.vs.index_documents(container, "o", "rec", "vr", record=_repo_record("django.po", "locale/django.po"))
    assert store.points == {}
    assert _levels_of_no_documents(store) == ["warning"]


@pytest.mark.asyncio
async def test_another_record_with_nothing_to_embed_keeps_the_warning() -> None:
    store = _Store()
    container = BlocksContainer(blocks=[
        Block(index=0, type=BlockType.TABLE, format=DataFormat.JSON, id="t0", data={"table_summary": ""}),
    ], block_groups=[])
    await store.vs.index_documents(
        container, "o", "rec", "vr", record=_repo_record("notes.txt", "docs/notes.txt", connector="DRIVE"))
    assert store.points == {}
    assert _levels_of_no_documents(store) == ["warning"]


def test_only_repo_files_of_record_type_file_are_skipped() -> None:
    from app.modules.code_graph.connectors import is_repo_file_without_points as skip

    assert skip("GITHUB", "FILE", "x.po", "")
    assert not skip("LOCAL REPOSITORY", "CODE_FILE", "x.po", "")
    assert not skip("DRIVE", "FILE", "x.po", "")
    assert not skip("LOCAL REPOSITORY", "FILE", "notes.txt", "docs/notes.txt")
    assert skip("LOCAL REPOSITORY", "FILE", "x.txt", "locale\\de\\x.txt")
