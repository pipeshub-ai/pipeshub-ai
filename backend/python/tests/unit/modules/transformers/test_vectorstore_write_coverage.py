"""What a finished write of a virtual record says it covered (``WriteCoverage``).

Only a first write that started from nothing and wrote every chunk reports coverage; a resumed run, a full replace of an
existing virtual record and a partial update report none. It travels as a return value into the resync and is never stored.
"""

from __future__ import annotations

import ast
import inspect
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from langchain_core.documents import Document

from app.modules.indexing.embed_resume import (
    EmbedAttempt,
    begin_attempt,
    end_attempt,
    mark_fresh_vrid,
)
from app.modules.transformers import swap_commit as swap_mod
from app.modules.transformers import vectorstore as vs_mod
from app.modules.transformers.vectorstore import VectorStore, WriteCoverage
from tests.unit.modules.transformers.test_vectorstore_resume import (
    COLL,
    ORG,
    RECORD,
    VRID,
    Chain,
    Cut,
    _bound_org,  # noqa: F401  (autouse fixture of the module under reuse)
)

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    end_attempt()
    yield
    end_attempt()


def _coverage_of_last_resync(chain: Chain) -> WriteCoverage | None:
    chain.store._resync_membership_after_write.assert_awaited()
    return chain.store._resync_membership_after_write.await_args.kwargs["coverage"]


async def _index(chain: Chain, *, fresh: bool, attempt: bool) -> None:
    container = await chain.parse()
    chain.store_blob(container, "rev1")
    if attempt:
        begin_attempt(EmbedAttempt(delivery_id="d1", rev="rev1", vrid=VRID, prior={}))
    mark_fresh_vrid(VRID if fresh else None)
    await chain.store.index_documents(container, ORG, RECORD, VRID)


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [True, False], ids=["resumable", "plain"])
async def test_a_first_full_write_reports_coverage(attempt: bool) -> None:
    chain = await Chain(items=30).start()
    await _index(chain, fresh=True, attempt=attempt)
    assert _coverage_of_last_resync(chain) == WriteCoverage(VRID, COLL, full=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [True, False], ids=["resumable", "plain"])
async def test_full_replace_gets_no_coverage(attempt: bool) -> None:
    # Kills: coverage returned whenever the write succeeded, without the first-index condition.
    chain = await Chain(items=30).start()
    await _index(chain, fresh=False, attempt=attempt)
    assert _coverage_of_last_resync(chain) is None


@pytest.mark.asyncio
async def test_resume_never_gets_coverage() -> None:
    # The first run is cut; the retry resumes and keeps the points the first one left, which it did not write itself.
    chain = await Chain().start()
    mark_fresh_vrid(VRID)
    with pytest.raises(Cut):
        await chain.attempt(cut_after=3)
    end_attempt()
    mark_fresh_vrid(VRID)  # even if the mark were still there: a resumed run reports nothing
    await chain.attempt()
    assert _coverage_of_last_resync(chain) is None


@pytest.mark.asyncio
async def test_a_failed_write_reaches_no_resync() -> None:
    chain = await Chain().start()
    mark_fresh_vrid(VRID)
    with pytest.raises(Cut):
        await chain.attempt(cut_after=2)
    chain.store._resync_membership_after_write.assert_not_awaited()


@pytest.mark.asyncio
async def test_coverage_does_not_leak_into_the_next_record() -> None:
    # Kills: coverage kept on the store or in a context variable instead of travelling as a return value. Record 1 is
    # fresh and full; record 2 is then resumed in the same task, and a summary write follows on the same store.
    first = await Chain(items=30).start()
    await _index(first, fresh=True, attempt=True)
    assert _coverage_of_last_resync(first) is not None
    end_attempt()

    second = await Chain().start()
    mark_fresh_vrid(VRID)
    with pytest.raises(Cut):
        await second.attempt(cut_after=3)
    end_attempt()
    second.store._resync_membership_after_write.reset_mock()
    mark_fresh_vrid(VRID)
    await second.attempt()  # the resumed run
    assert _coverage_of_last_resync(second) is None

    second.store._resync_membership_after_write.reset_mock()
    second.store._build_record_summary_document = lambda *a, **k: Document(  # type: ignore[method-assign]
        page_content="summary", metadata={"blockId": f"{VRID}_summary", "virtualRecordId": VRID, "orgId": ORG}
    )
    second.store.delete_blocks_by_ids = AsyncMock()  # type: ignore[method-assign]
    second.store.require_epochs_current = AsyncMock()  # type: ignore[method-assign]
    mark_fresh_vrid(VRID)
    await second.store.index_record_summary(RECORD, VRID, ORG, object())
    assert second.store._resync_membership_after_write.await_args.kwargs.get("coverage") is None
    for store in (first.store, second.store):
        assert not [v for v in vars(store).values() if isinstance(v, WriteCoverage)]


def test_coverage_is_call_stack_only() -> None:
    source = inspect.getsource(vs_mod)
    assert "ContextVar" not in source.split("class WriteCoverage")[1].split("class _PointLog")[0]
    assert not any(isinstance(v, __import__("contextvars").ContextVar) and "overage" in v.name for v in vars(vs_mod).values())
    with pytest.raises(AttributeError):
        WriteCoverage(VRID, COLL, True).full = False  # type: ignore[misc]  # frozen


def _all_subclasses(cls: type) -> set[type]:
    found: set[type] = set()
    for sub in cls.__subclasses__():
        found |= {sub} | _all_subclasses(sub)
    return found


def app_subclasses_of_vector_store() -> set[type]:
    """Every subclass of VectorStore defined in application code that is imported in this process.

    Test-local subclasses (their module is a test module, and they live only as long as the garbage collector lets them) are
    left out, so the walk does not depend on which tests ran before it.
    """
    return {c for c in _all_subclasses(VectorStore) if c.__module__.startswith("app.")}


def accepts_coverage(cls: type) -> None:
    param = inspect.signature(cls._resync_membership_after_write).parameters.get("coverage")  # type: ignore[attr-defined]
    assert param is not None and param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is None, cls


def test_resync_overrides_accept_coverage() -> None:
    # Every application subclass that exists is checked, whichever edition defines it. The walk finds only the subclasses whose
    # module is imported, so an edition's own test imports its subclass and asserts it is in the set (see the test beside it).
    for cls in {VectorStore} | app_subclasses_of_vector_store():
        accepts_coverage(cls)


def test_the_override_check_rejects_a_subclass_that_does_not_accept_coverage() -> None:
    # Kills: a check that cannot fail. A subclass written the old way, and one written right, are told apart.
    class Old(VectorStore):
        async def _resync_membership_after_write(self, virtual_record_id, record_id=None) -> None:  # type: ignore[override]
            return None

    class Right(VectorStore):
        async def _resync_membership_after_write(self, virtual_record_id, record_id=None, *, coverage=None) -> None:  # type: ignore[override]
            return None

    with pytest.raises(AssertionError):
        accepts_coverage(Old)
    accepts_coverage(Right)
    assert Old not in app_subclasses_of_vector_store()  # test-local classes never enter the walk, whatever ran before


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [True, False], ids=["resumable", "plain"])
async def test_a_reconciliation_never_reports_coverage_even_on_a_fresh_vrid(attempt: bool) -> None:
    # Kills: a reconciliation (partial update) that hands coverage to the resync.
    chain = await Chain(items=30).start()
    container = await chain.parse()
    chain.store_blob(container, "rev1")
    if attempt:
        begin_attempt(EmbedAttempt(delivery_id="d1", rev="rev1", vrid=VRID, prior={}))
    mark_fresh_vrid(VRID)  # worst case: the fresh mark is set, the write is still partial
    await chain.store.index_documents(container, ORG, RECORD, VRID, is_reconciliation=True)
    assert _coverage_of_last_resync(chain) is None


def _resync_calls(module: object) -> list[tuple[str, ast.Call]]:
    tree = ast.parse(inspect.getsource(module))
    found: list[tuple[str, ast.Call]] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        found.extend(
            (fn.name, node)
            for node in ast.walk(fn)
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "_resync_membership_after_write"
        )
    return found


def test_only_index_documents_passes_coverage_and_only_from_create_embeddings() -> None:
    # Kills: summary, class-unit, heal, rekey or swap writers passing coverage; a coverage source other than _create_embeddings.
    calls = _resync_calls(vs_mod) + _resync_calls(swap_mod)
    assert len(calls) >= 6, calls
    for fn_name, call in calls:
        kw = {k.arg: k.value for k in call.keywords}
        if fn_name == "index_documents":
            assert isinstance(kw.get("coverage"), ast.Name) and kw["coverage"].id == "coverage", fn_name
        else:
            assert "coverage" not in kw, f"{fn_name} passes coverage"
    src = inspect.getsource(vs_mod.VectorStore.index_documents)
    assigns = [
        n for n in ast.walk(ast.parse(src.lstrip()))
        if isinstance(n, (ast.Assign, ast.AnnAssign))
        and any(getattr(t, "id", None) == "coverage" for t in ([n.target] if isinstance(n, ast.AnnAssign) else n.targets))
    ]
    sources = sorted(ast.unparse(a.value) if a.value is not None else "None" for a in assigns)
    assert len(assigns) == 2 and sources[0] == "None" and "_create_embeddings" in sources[1], sources
