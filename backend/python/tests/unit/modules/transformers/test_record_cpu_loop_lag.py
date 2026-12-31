"""Chunking large records must not starve the event loop the records share.

Sentence-splitting a record is pure-Python CPU work run in a thread, and a thread holds the GIL while
it runs. A burst of large text records (a repository's locale files, ~10k sentences each) chunked in
the loop's default executor ran in up to 32 threads at once, and the loop waited seconds for the GIL
between two of its own steps. Chunking now runs on two threads; the GIL runs one at a time anyway.
"""
import asyncio
import concurrent.futures
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.documents import Document

import app.modules.transformers.vectorstore as vectorstore
from app.models.blocks import (
    Block,
    BlockGroup,
    BlocksContainer,
    BlockType,
    CodeMetadata,
    DataFormat,
    GroupSubType,
    GroupType,
)
from tests.unit.modules.transformers.test_vectorstore_deep import _make_vectorstore

# 8 records of 8 blocks of _TEXT chunked at once kept the loop waiting 0.22-0.34 s on a thread each, 0.01-0.04 s on two.
_RECORDS = 8
_BLOCKS = 8
# Short sentences, like a locale file's values: many points per block, and the most splitting work.
_TEXT = " ".join(f"Bitte bitten Sie Ihren Administrator um eine neue Einladung {i}." for i in range(60))


def _container(blocks: int) -> BlocksContainer:
    return BlocksContainer(blocks=[
        Block(index=i, type=BlockType.TEXT, format=DataFormat.TXT, data=_TEXT) for i in range(blocks)
    ], block_groups=[])


def _record(n: int, container: BlocksContainer) -> MagicMock:
    return MagicMock(id=f"rec-{n}", virtual_record_id=f"vr-{n}", org_id="org-1", semantic_metadata=None,
                     record_name="de-DE.json", external_record_id="locales/de-DE.json", block_containers=container)


def _store() -> MagicMock:
    vs = _make_vectorstore()
    vs.get_embedding_model_instance = AsyncMock(return_value=False)
    vs._process_document_chunks = AsyncMock()
    vs.delete_blocks_by_ids = AsyncMock()
    return vs


async def _index_burst(vs: MagicMock, records: int = _RECORDS, blocks: int = _BLOCKS) -> float:
    """Index ``records`` large text records at once; returns the loop's worst lateness meanwhile."""
    worst = 0.0
    done = asyncio.Event()

    async def probe() -> None:
        nonlocal worst
        while not done.is_set():
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            worst = max(worst, time.perf_counter() - t - 0.01)

    watcher = asyncio.create_task(probe())
    containers = [_container(blocks) for _ in range(records)]
    await asyncio.gather(*[
        vs.index_documents(c, "org-1", f"rec-{n}", f"vr-{n}", record=_record(n, c)) for n, c in enumerate(containers)
    ])
    done.set()
    await watcher
    return worst


@pytest.mark.asyncio
async def test_a_burst_of_large_records_is_chunked_two_at_a_time_off_the_loop(monkeypatch) -> None:
    active, most, threads = 0, 0, set()
    guard = threading.Lock()
    split = vectorstore._process_text_blocks

    def counted(*args: object, **kwargs: object) -> list:
        nonlocal active, most
        with guard:
            active += 1
            most = max(most, active)
            threads.add(threading.current_thread().name)
        try:
            return split(*args, **kwargs)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(vectorstore, "_process_text_blocks", counted)
    vs = _store()
    await _index_burst(vs, records=8, blocks=4)

    assert vs._process_document_chunks.await_count == 8
    assert most <= 2
    assert threads and all(name.startswith("record-cpu") for name in threads)


@pytest.mark.asyncio
@pytest.mark.usefixtures("frozen_heap")
async def test_the_loop_waits_less_than_with_a_thread_per_record(monkeypatch) -> None:
    # The suite's heap is frozen as the service freezes its start-up heap: a gen-2 walk of it is not chunking.
    two_threads = vectorstore._RECORD_CPU, vectorstore._SMALL_RECORD_CPU
    two, spread = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=_RECORDS) as per_record:
        # Alternated, and the best of each kept: one pause of a shared runner decides neither side.
        for _ in range(2):
            monkeypatch.setattr(vectorstore, "_RECORD_CPU", two_threads[0])
            monkeypatch.setattr(vectorstore, "_SMALL_RECORD_CPU", two_threads[1])
            two.append(await _index_burst(_store()))
            # The control: the same burst with a thread per record, as the loop's default executor ran it.
            monkeypatch.setattr(vectorstore, "_RECORD_CPU", per_record)
            monkeypatch.setattr(vectorstore, "_SMALL_RECORD_CPU", per_record)
            spread.append(await _index_burst(_store()))
    assert min(two) < min(spread), f"the loop stalled {two}s, {spread}s with a thread per record"


# BM25 sparse vectors are pure-Python work too, one call per embedding batch: a burst of batches ran in up to 32
# default-executor threads, all holding the GIL against the loop. They now run on two threads of their own, beside
# chunking's two rather than behind them.


class _CountingBm25:
    """A fastembed BM25 stand-in that records the threads and concurrency of ``embed`` and holds each call until
    ``release`` is set."""

    def __init__(self) -> None:
        self.guard = threading.Lock()
        self.release = threading.Event()
        self.active = self.most = self.entered = 0
        self.threads: set[str] = set()

    def embed(self, texts: list[str]) -> list[MagicMock]:
        with self.guard:
            self.active += 1
            self.entered += 1
            self.most = max(self.most, self.active)
            self.threads.add(threading.current_thread().name)
        try:
            assert self.release.wait(10), "never released"
            return [MagicMock(indices=[len(t)], values=[1.0]) for t in texts]
        finally:
            with self.guard:
                self.active -= 1


def _sparse_store(model: _CountingBm25) -> MagicMock:
    from app.services.vector_db.sparse_embeddings import SparseEmbedder

    vs = _make_vectorstore(supports_sparse=True)
    embedder = SparseEmbedder()
    embedder._model = model
    vs._sparse_embedder = embedder
    return vs


@pytest.mark.asyncio
async def test_sparse_batches_run_on_their_own_two_threads() -> None:
    model = _CountingBm25()
    model.release.set()
    vs = _sparse_store(model)

    results = await asyncio.gather(*[vs._compute_sparse_embeddings(["ab", "abc"]) for _ in range(4)])

    assert [[v.indices for v in r] for r in results] == [[[2], [3]]] * 4
    assert model.threads and all(name.startswith("sparse-cpu") for name in model.threads), model.threads


@pytest.mark.asyncio
async def test_a_burst_of_sparse_batches_runs_at_most_two_at_a_time() -> None:
    from tests.support.eventually import until

    model = _CountingBm25()
    vs = _sparse_store(model)
    burst = asyncio.gather(*[vs._compute_sparse_embeddings([f"text {n}"]) for n in range(8)])
    # Every batch is either in embed (held) or queued on the sparse executor: then nothing more can start. (Before it
    # existed, every batch went to the loop's default executor, so all eight entered.)
    pool = getattr(vectorstore, "_SPARSE_CPU", None)
    queued = pool._work_queue.qsize if pool is not None else lambda: 0
    try:
        assert await until(lambda: model.entered == 8 or (model.entered == 2 and queued() == 6))
    finally:
        model.release.set()
    results = await burst

    assert len(results) == 8 and model.entered == 8
    assert model.most <= 2, f"{model.most} sparse batches held the GIL at once"


@pytest.mark.asyncio
async def test_sparse_batches_do_not_wait_behind_chunking() -> None:
    """Guard: with both record threads busy chunking, a batch of a record already embedding still gets its vectors."""
    from tests.support.eventually import until

    model = _CountingBm25()
    model.release.set()
    vs = _sparse_store(model)
    chunking = threading.Event()
    loop = asyncio.get_running_loop()
    held = [loop.run_in_executor(vectorstore._RECORD_CPU, chunking.wait, 20) for _ in range(2)]  # past until()'s 10 s
    try:
        sparse = asyncio.ensure_future(vs._compute_sparse_embeddings(["text"]))
        assert await until(sparse.done), "the sparse batch queued behind chunking"
        assert [v.indices for v in sparse.result()] == [[4]]
    finally:
        chunking.set()
        await asyncio.gather(*held)


# Two large files held both record threads for as long as they took to cut (3 s per MB), and every small file behind them waited.


@pytest.mark.asyncio
@pytest.mark.parametrize(("sentences", "waits"), [(200, False), (5_000, True)], ids=["small", "large"])
async def test_a_small_record_does_not_wait_behind_two_large_ones(sentences: int, waits: bool) -> None:
    """Every step of a small record, from its cutting to its batches; a third large one still waits for a thread."""
    vs = _make_vectorstore()
    vs.get_embedding_model_instance = AsyncMock(return_value=False)
    vs.delete_blocks_by_ids = AsyncMock()
    vs._embed_and_upsert_documents = AsyncMock()
    text = " ".join(f"This is sentence number {i} of the file." for i in range(sentences))
    container = BlocksContainer(
        blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data=text)], block_groups=[])
    free = threading.Event()
    loop = asyncio.get_running_loop()
    held = [loop.run_in_executor(vectorstore._RECORD_CPU, free.wait, 20) for _ in range(2)]
    try:
        indexed = asyncio.ensure_future(
            vs.index_documents(container, "org-1", "rec-0", "vr-0", record=_record(0, container)))
        done, _ = await asyncio.wait({indexed}, timeout=1 if waits else 10)
        assert bool(done) is not waits
        assert bool(vs._embed_and_upsert_documents.await_count) is not waits
    finally:
        free.set()
        await asyncio.gather(*held)
        await indexed


@pytest.mark.parametrize(("data", "small"), [
    ([None, "a" * 20_000], True),
    (["a" * 50_001], False),
    (["a"] * 2_000, False),
    ([{"row_natural_language_text": "a" * 200, "row_number": 1}] * 50, True),
    ([{"row_natural_language_text": "a" * 2_000, "row_number": 1}] * 50, False),
], ids=["short", "long", "many", "short-rows", "long-rows"])
def test_a_step_is_small_by_the_text_it_reads(data: list, small: bool) -> None:
    assert (vectorstore._record_cpu(data) is vectorstore._SMALL_RECORD_CPU) is small


@pytest.mark.asyncio
async def test_a_step_waiting_on_the_embedding_server_leaves_a_thread_for_other_small_records() -> None:
    free = threading.Event()
    loop = asyncio.get_running_loop()
    held = loop.run_in_executor(vectorstore._SMALL_RECORD_CPU, free.wait, 20)
    try:
        assert await asyncio.wait_for(loop.run_in_executor(vectorstore._SMALL_RECORD_CPU, lambda: "ran"), 10) == "ran"
    finally:
        free.set()
        await held


@pytest.mark.asyncio
@pytest.mark.parametrize(("classes", "small"), [(3, True), (150, False)], ids=["few", "many"])
@pytest.mark.parametrize("step", ["index", "unit-ids"])
async def test_class_docstrings_count_as_text_a_code_step_reads(monkeypatch, step: str, classes: int, small: bool) -> None:
    """A class unit is built from its group's signature and docstring, which no block's data holds."""
    pools: list[object] = []
    run = vectorstore.to_thread_in

    async def noted(executor: object, fn: object, *args: object, **kwargs: object) -> object:
        if fn is vectorstore.code_documents_for_record:
            pools.append(executor)
        return await run(executor, fn, *args, **kwargs)

    monkeypatch.setattr(vectorstore, "to_thread_in", noted)
    container = BlocksContainer(
        blocks=[Block(index=0, type=BlockType.CODE, format=DataFormat.CODE, data={"text": "x = 1"})],
        block_groups=[BlockGroup(
            index=i, type=GroupType.CODE, sub_type=GroupSubType.CODE_CLASS,
            code_metadata=CodeMetadata(signature=f"class C{i}:", docstring="d" * 400),
        ) for i in range(classes)],
    )
    vs, record = _store(), _record(0, container)
    if step == "index":
        await vs.index_documents(container, "org-1", "rec-0", "vr-0", record=record)
    else:
        await vs._code_unit_ids(record)

    assert pools == [vectorstore._SMALL_RECORD_CPU if small else vectorstore._RECORD_CPU]


def _pools_of(monkeypatch, step: str) -> list[object]:
    """The executors ``step`` (a function of the vector store module) is given, in call order."""
    pools: list[object] = []
    run, wanted = vectorstore.to_thread_in, getattr(vectorstore, step)

    async def noted(executor: object, fn: object, *args: object, **kwargs: object) -> object:
        if fn is wanted:
            pools.append(executor)
        return await run(executor, fn, *args, **kwargs)

    monkeypatch.setattr(vectorstore, "to_thread_in", noted)
    return pools


def _pool(small: bool) -> object:
    return vectorstore._SMALL_RECORD_CPU if small else vectorstore._RECORD_CPU


@pytest.mark.asyncio
@pytest.mark.parametrize(("context", "small"), [("", True), ("c" * 62, False)], ids=["no-context", "context"])
async def test_planning_batches_counts_the_context_line_of_each_document(monkeypatch, context: str, small: bool) -> None:
    pools = _pools_of(monkeypatch, "_plan_batches")
    vs = _make_vectorstore()
    vs._embed_and_upsert_documents = AsyncMock()
    documents = [Document(page_content=f"text {i:04}", metadata={
        "virtualRecordId": "vr-0", "blockId": f"b{i}", **({vectorstore._INDEX_CONTEXT: context} if context else {}),
    }) for i in range(1_000)]
    await vs._process_document_chunks(documents, "rec-0", "collection")
    assert pools == [_pool(small)]


def test_planning_on_the_loop_counts_the_context_line() -> None:
    documents = [Document(page_content="text", metadata={vectorstore._INDEX_CONTEXT: "c" * 400}) for _ in range(60)]
    assert not vectorstore._plans_inline(documents)


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "small"), [("a.py", True), ("d/" * 100 + "a.py", False)], ids=["short", "long"])
@pytest.mark.parametrize("step", ["index", "unit-ids", "residue"])
async def test_a_code_step_counts_the_line_that_leads_each_unit(monkeypatch, step: str, path: str, small: bool) -> None:
    pools = _pools_of(monkeypatch, "code_residue_documents" if step == "residue" else "code_documents_for_record")
    container = BlocksContainer(blocks=[
        Block(index=i, type=BlockType.CODE, format=DataFormat.CODE, data={"text": f"x{i} = 1"}) for i in range(250)
    ], block_groups=[])
    vs, record = _store(), _record(0, container)
    record.external_record_id = path
    if step == "index":
        await vs.index_documents(container, "org-1", "rec-0", "vr-0", record=record)
    elif step == "unit-ids":
        await vs._code_unit_ids(record)
    else:  # an update that only deletes a block
        await vs.index_documents(BlocksContainer(blocks=[], block_groups=[]), "org-1", "rec-0", "vr-0", record=record,
                                 block_ids_to_delete={"gone"}, is_reconciliation=True,
                                 member_blocks=container.blocks)
    assert pools == [_pool(small)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "small"), [("a", True), ("n" * 200, False)], ids=["short", "long"])
async def test_cutting_text_counts_the_line_that_leads_a_code_text_block(monkeypatch, name: str, small: bool) -> None:
    pools: list[object] = []
    run = vectorstore.to_thread_timed_from_start

    async def noted(fn: object, timeout: float, executor: object) -> object:
        pools.append(executor)
        return await run(fn, timeout, executor)

    monkeypatch.setattr(vectorstore, "to_thread_timed_from_start", noted)
    container = BlocksContainer(
        blocks=[Block(index=i, type=BlockType.TEXT, format=DataFormat.CODE, data=f"x{i} = 1", parent_index=0)
                for i in range(300)],
        block_groups=[BlockGroup(index=0, type=GroupType.TEXT_SECTION, name=name)])
    assert all(map(vectorstore._is_code_text, container.blocks))
    await _store().index_documents(container, "org-1", "rec-0", "vr-0", record=_record(0, container))
    assert pools == [_pool(small)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("words", "small"), [(100, True), (20_000, False)], ids=["short", "long"])
async def test_the_context_step_counts_the_text_of_group_points(monkeypatch, words: int, small: bool) -> None:
    """A table's summary is in its group, not in a block."""
    pools = _pools_of(monkeypatch, "_add_index_context")
    container = BlocksContainer(blocks=[], block_groups=[
        BlockGroup(index=0, type=GroupType.TABLE, data={"table_summary": "word " * words})])
    await _store().index_documents(container, "org-1", "rec-0", "vr-0", record=_record(0, container))
    assert pools == [_pool(small)]
