"""The search trace: what a traced search says about its access checks and its route.

Uses the fakes of ``test_narrow_access_fallback`` (a vector store that honours ``must``/``should``, a graph whose
enumeration may over-admit). The contract tested here:

* a search inside ``recording()`` notes every access check (asked, granted) and its route;
* each call has its own trace, concurrent calls included;
* a task started with an emptied context, the code inside ``isolated()`` and the shadow comparator record nothing;
* a check that could not run is ``unavailable``, not a denial; the delegated caller's narrowing is applied to ``granted``;
* source diversity's candidate checks are kept apart from the page's, and its record-id read is a route change;
* every hit-admission ``check_access`` call site in ``retrieval_service.py`` is watched and has its own note (a static check).
* not recording: the notes do nothing, keep nothing, and the search answers as it did.
"""

from __future__ import annotations

import ast
import asyncio
import contextvars
import pathlib
import random
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.core.org_context import spawn_detached, spawn_in_request
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval import search_trace
from tests.unit.modules.retrieval import test_narrow_access_fallback as fx

# These tests describe the container path, which a deployment turns on.
pytestmark = pytest.mark.usefixtures("container_filter_on")

if TYPE_CHECKING:
    from collections.abc import Iterator

#: Whether this tree has the delegated-caller check (an agent searching for a caller); the tests that need it skip without.
HAS_CALLER_CHECK = hasattr(mod.RetrievalService, "_within_caller_access")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("SEARCH_NARROW_ACCESS_FALLBACK", raising=False)
    monkeypatch.delenv("FUSION_RECORD_CUT", raising=False)
    # The diversity tests need the default pool (wider than every limit used here) to reach the candidate read.
    for knob in ("SEARCH_DIVERSITY_POOL", "SEARCH_DIVERSITY_WINDOW", "SEARCH_DIVERSITY_PER_SOURCE"):
        monkeypatch.delenv(knob, raising=False)
    mod._user_cache.clear()
    mod.narrow_access_memo.clear()
    with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})):
        yield
    mod._user_cache.clear()
    mod.narrow_access_memo.clear()


def _world(readable_share: float, seed: int = 5, records: int = 240) -> tuple[fx._Corpus, set[str]]:
    corpus = fx._corpus(seed, records=records)
    rnd = random.Random(seed)
    readable = set(rnd.sample(corpus.vrids, max(1, int(len(corpus.vrids) * readable_share))))
    return corpus, readable


def _svc(
    corpus: fx._Corpus, readable: set[str], *, containers: bool = True, enumerated: set[str] | None = None
) -> tuple[mod.RetrievalService, AsyncMock]:
    graph = fx._graph(fx._Access(readable, set(readable) if enumerated is None else enumerated))
    return fx._service(fx._FakeStore(list(corpus.points)), graph, containers=containers), graph


def _hits(response: dict) -> set[str]:
    return {h["metadata"]["virtualRecordId"] for h in response.get("searchResults", [])}


async def test_a_container_search_notes_its_access_check_and_its_route() -> None:
    corpus, readable = _world(0.95)
    svc, graph = _svc(corpus, readable)

    with search_trace.recording() as trace:
        out = await svc.search_with_filters(["q"], "alice", fx.ORG, limit=5)

    call = trace.last
    assert len(trace.calls) == 1
    assert call is not None and call.path == "container" and call.memo is False and call.collections == ("records",)
    assert call.checks, "the attempt loop checks the hits it fetched"
    assert all(c.granted <= c.asked for c in call.checks)
    assert call.granted == call.asked & readable                      # granted is what the access check answered
    assert all(c.form == "vrid" and c.nodes == frozenset() for c in call.checks), "the container attempts ask by id alone"
    assert _hits(out) <= call.granted
    assert call.asked == {a for c in graph.check_access.await_args_list for a in c.kwargs["virtual_record_ids"]}


async def test_a_record_id_search_notes_the_hit_check() -> None:
    corpus, readable = _world(0.6)
    svc, _ = _svc(corpus, readable, containers=False)

    with search_trace.recording() as trace:
        out = await svc.search_with_filters(["q"], "alice", fx.ORG, limit=5)

    call = trace.last
    assert call is not None and call.path == "record_id" and call.memo is False
    assert call.asked and call.granted == call.asked & readable
    assert _hits(out) <= call.granted
    # asked by record node as well: the trace keeps the call as issued
    last = call.checks[-1]
    assert last.form == "node" and last.nodes == {f"rec-{v}" for v in last.asked}


async def test_a_replaced_container_search_and_the_memo_are_noted() -> None:
    """1 % readable: the container page cannot be served, the record-id search replaces it and the scope is remembered."""
    corpus = fx._corpus(3, records=2000)
    readable = set(random.Random(3).sample(corpus.vrids, 20))
    svc, _ = _svc(corpus, readable)

    with search_trace.recording() as trace:
        await svc.search_with_filters(["q"], "alice", fx.ORG, limit=10)
        await svc.search_with_filters(["q"], "alice", fx.ORG, limit=10)

    first, second = trace.calls
    assert first.path == "container_record_id" and first.memo is False
    assert first.granted <= readable and first.asked - first.granted      # something was denied: that is why it moved
    assert second.path == "record_id" and second.memo is True


async def test_each_call_has_its_own_trace_and_concurrent_calls_do_not_merge() -> None:
    corpus, readable = _world(1.0)
    svc, _ = _svc(corpus, readable)

    with search_trace.recording() as trace:
        await svc.search_with_filters(["q"], "alice", fx.ORG, limit=5)
        await asyncio.gather(
            svc.search_with_filters(["a"], "alice", fx.ORG, limit=3),
            svc.search_with_filters(["b"], "alice", fx.ORG, limit=7),
        )

    assert len(trace.calls) == 3
    assert all(c.path == "container" and c.checks for c in trace.calls)
    # each call asked about what its own limit fetched: a call of limit 3 asks about fewer ids than one of limit 7
    by_limit = {3: trace.calls[1], 7: trace.calls[2]}
    assert len(by_limit[3].asked) < len(by_limit[7].asked)
    assert len(trace.calls[0].checks) == 1


async def test_a_task_started_with_an_emptied_context_records_nothing() -> None:
    corpus, readable = _world(0.9)
    svc, _ = _svc(corpus, readable)

    with search_trace.recording() as trace:
        task = asyncio.get_running_loop().create_task(
            svc.search_with_filters(["q"], "alice", fx.ORG, limit=5), context=contextvars.Context()
        )
        await task

    assert trace.calls == []


async def test_a_task_that_copies_the_context_records_into_the_same_trace() -> None:
    corpus, readable = _world(0.9)
    svc, _ = _svc(corpus, readable)

    with search_trace.recording() as trace:
        await asyncio.create_task(svc.search_with_filters(["q"], "alice", fx.ORG, limit=5))

    assert len(trace.calls) == 1 and trace.calls[0].checks


async def test_the_shadow_comparators_searches_are_not_recorded() -> None:
    """The scoped search the comparator runs (``run_scoped``, handed to ``ShadowComparator.submit``) records nothing, however it
    is started: the real path is a detached task, and a copy of this context would reach it just the same."""
    corpus, readable = _world(1.0)
    svc, _ = _svc(corpus, readable)
    shadow = MagicMock()
    svc._shadow = shadow
    plan = mod._QueryPlan(dense=[[0.1]], sparse=[None])
    svc._submit_shadow(["q"], {"must": {"orgId": fx.ORG}, "should": {}}, 20, fx.ORG, "u", "ukey", frozenset({"c1"}), (), plan, {"v1"}, {"v1": "r1"})
    run_scoped, comparator_check = shadow.submit.call_args.args[4:6]

    with search_trace.recording() as trace:
        await run_scoped("scope-filter")
        await asyncio.create_task(run_scoped("scope-filter"))      # a task that copies this context
        await comparator_check({"v1"})
        assert search_trace.active(), "the recording itself is untouched by the isolation"

    assert trace.calls == []


async def test_not_recording_the_notes_do_nothing_and_the_answer_is_the_same() -> None:
    corpus, readable = _world(0.5)
    svc, _ = _svc(corpus, readable)
    plain = await svc.search_with_filters(["q"], "alice", fx.ORG, limit=5)
    mod._user_cache.clear()
    mod.narrow_access_memo.clear()
    svc2, _ = _svc(corpus, readable)
    with search_trace.recording():
        traced = await svc2.search_with_filters(["q"], "alice", fx.ORG, limit=5)

    assert traced == plain
    assert search_trace.active() is False

    consumed: list[int] = []

    def ids() -> Iterator[str]:
        for i in ("a", "b"):
            consumed.append(1)
            yield i

    search_trace.note_access_check(ids(), ids())          # not recording: the iterables are never read
    search_trace.note_path("container", memo=True, collections=["c"])
    assert consumed == []


async def test_a_note_outside_any_traced_call_is_kept_in_a_call_of_its_own() -> None:
    with search_trace.recording() as trace:
        search_trace.note_access_check(["a", "b"], ["a", "z"])
        search_trace.note_path("record_id", memo=False, collections=["c1"])

    call = trace.last
    assert call is not None
    assert call.asked == {"a", "b"} and call.granted == {"a"}       # granted is cut to asked
    assert (call.path, call.memo, call.collections) == ("record_id", False, ("c1",))


async def test_the_recorder_is_gone_after_the_block() -> None:
    with search_trace.recording():
        assert search_trace.active()
    assert not search_trace.active()
    with search_trace.recording():
        with search_trace.isolated():
            assert not search_trace.active()
        assert search_trace.active()


# ---- what each kind of check records -----------------------------------------------------------------------------------
def _svc_spy(
    corpus: fx._Corpus, readable: set[str], *, containers: bool = True, enumerated: set[str] | None = None
) -> tuple[mod.RetrievalService, AsyncMock, list[dict]]:
    graph = fx._graph(fx._Access(readable, set(readable) if enumerated is None else enumerated))
    calls: list[dict] = []
    inner = graph.check_access.side_effect

    async def spy(user_key: str, org_id: str, **kw: object) -> object:
        vrids, nodes = list(kw.get("virtual_record_ids") or ()), list(kw.get("node_ids") or ())
        res = await inner(user_key, org_id, **kw)
        granted = set(res.records_by_vrid) & set(vrids)
        if nodes:  # asked by record node as well (the record-id hit check): a citable node admits its id
            citable = res.node_ids - res.placeholder_ids
            granted |= {v for v, n in zip(vrids, nodes, strict=True) if n in citable}
        calls.append({"vrids": frozenset(vrids), "granted": frozenset(granted)})
        return res

    graph.check_access.side_effect = spy
    return fx._service(fx._FakeStore(list(corpus.points)), graph, containers=containers), graph, calls


async def test_a_check_that_could_not_run_is_unavailable_not_all_denied() -> None:
    corpus, readable = _world(1.0)
    svc, graph = _svc(corpus, readable)
    graph.check_access.side_effect = PermissionVerificationUnavailableError("graph down")

    with search_trace.recording() as trace:
        out = await svc.search_with_filters(["q"], "alice", fx.ORG, limit=5)

    call = trace.last
    assert call is not None and call.unavailable
    assert [c.unavailable for c in call.checks] == [True] and call.checks[0].granted == frozenset()
    assert call.asked == frozenset() and call.granted == frozenset(), "an unavailable check is neither asked nor denied"
    assert not out.get("searchResults")


async def test_the_selection_branch_of_the_hit_check_is_recorded() -> None:
    """``_keep_permitted_hits`` with scopes (a selection) asks by virtual record id and notes the answer."""
    corpus, readable = _world(0.5)
    svc, _ = _svc(corpus, readable, containers=False)
    hits = [{"metadata": {"virtualRecordId": v}} for v in sorted(corpus.vrids)[:12]]
    accessible = {v["metadata"]["virtualRecordId"]: f"rec-{v['metadata']['virtualRecordId']}" for v in hits}

    with search_trace.recording() as trace:
        kept = await svc._keep_permitted_hits(hits, accessible, "alice", fx.ORG, scopes=[object()])

    (check,) = trace.last.checks
    assert check.form == "vrid" and check.nodes == frozenset()
    assert check.asked == set(accessible) and check.granted == set(kept) == set(accessible) & readable


@pytest.mark.parametrize("seed", [81234, 55117])
async def test_every_hit_admission_check_is_traced_over_generated_worlds(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    rnd = random.Random(seed)
    seen: dict[str, int] = {}
    for _ in range(60):
        corpus = fx._corpus(rnd.randrange(10**6), records=rnd.choice((60, 240, 900, 2000)))
        share = rnd.choice((1.0, 0.95, 0.8, 0.5, 0.2, 0.05, 0.01))
        readable = set(rnd.sample(corpus.vrids, max(1, int(len(corpus.vrids) * share))))
        over = readable | set(rnd.sample(corpus.vrids, rnd.randint(0, len(corpus.vrids) // 3)))
        containers = rnd.random() < 0.6
        monkeypatch.setenv("SEARCH_NARROW_ACCESS_FALLBACK", rnd.choice(("0", "1")))
        diversity = rnd.random() < 0.4
        monkeypatch.setenv("SEARCH_SOURCE_DIVERSITY", "true") if diversity else monkeypatch.delenv("SEARCH_SOURCE_DIVERSITY", raising=False)
        mod.narrow_access_memo.clear()
        mod._user_cache.clear()
        svc, _graph, calls = _svc_spy(corpus, readable, containers=containers, enumerated=over)
        with search_trace.recording() as trace:
            for _rep in range(rnd.choice((1, 2))):           # the repeat exercises the memo
                calls.clear()
                out = await svc.search_with_filters(
                    ["q"], "alice", fx.ORG, limit=rnd.choice((3, 5, 10, 20, 40)), knowledge_search=diversity)
                call = trace.last
                admission = [c for c in calls if c["vrids"]]
                assert call is not None
                assert [c.asked for c in call.checks] == [c["vrids"] for c in admission]
                assert [c.granted for c in call.checks] == [c["granted"] for c in admission], "the trace's grants are the graph's"
                assert call.path in {"container", "container_record_id", "record_id"} and call.collections == ("records",)
                assert {h["metadata"]["virtualRecordId"] for h in out.get("searchResults", [])} <= call.granted | call.candidates_granted
                if diversity and call.candidates_asked:
                    seen["candidates"] = seen.get("candidates", 0) + 1
                for tag, hit in (("path:" + call.path, True), ("memo", bool(call.memo)), ("multi", len(call.checks) >= 2)):
                    seen[tag] = seen.get(tag, 0) + bool(hit)
    for tag in ("path:container", "path:container_record_id", "path:record_id", "memo", "multi"):
        assert seen.get(tag), (tag, seen)


@pytest.mark.parametrize("seed", [81234, 55117])
async def test_source_diversity_keeps_candidate_checks_apart_and_marks_its_record_id_read(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """The deeper read can fall short and take the record-id search while the page stays on the container path: the route then
    depends on the user's own record list, so the trace says so; its checks are phase ``candidates``, never the page's."""
    monkeypatch.setenv("SEARCH_NARROW_ACCESS_FALLBACK", "1")
    monkeypatch.setenv("SEARCH_SOURCE_DIVERSITY", "true")
    rnd = random.Random(seed)
    reached = labelled = 0
    for _ in range(80):
        corpus = fx._corpus(rnd.randrange(10**6), records=rnd.choice((240, 900, 2000)))
        readable = set(rnd.sample(corpus.vrids, max(1, int(len(corpus.vrids) * rnd.choice((0.5, 0.2, 0.1, 0.05))))))
        mod.narrow_access_memo.clear()
        mod._user_cache.clear()
        graph = fx._graph(fx._Access(readable, set(readable)))
        store = fx._FakeStore(list(corpus.points))
        svc = fx._service(store, graph)
        with search_trace.recording() as trace:
            out = await svc.search_with_filters(["q"], "alice", fx.ORG, limit=rnd.choice((3, 5, 10)), knowledge_search=True)
        call = trace.last
        if any(store.used_record_ids()) and call.path == "container":
            assert call.candidates_path == "record_id", "the deeper read ran by record ids and the trace does not say so"
            labelled += 1
        assert call.candidates_granted <= readable and call.granted <= readable
        assert {h["metadata"]["virtualRecordId"] for h in out.get("searchResults", [])} <= call.granted | call.candidates_granted
        reached += bool(call.candidates_asked)
    assert reached, "no world reached the candidate read: the test is vacuous"
    assert labelled, "no container page ran a record-id candidate read: the route label was never exercised"


async def test_search_lexical_is_traced_like_a_search() -> None:
    corpus, readable = _world(0.6)
    svc, _, calls = _svc_spy(corpus, readable, containers=False)

    with search_trace.recording() as trace:
        out = await svc.search_lexical(["q"], "alice", fx.ORG, limit=10)

    assert len(trace.calls) == 1 and trace.calls[0].checks
    assert trace.calls[0].path == "record_id" and trace.calls[0].collections == ("records",)
    returned = {h.virtual_record_id for hits in out.hits for h in hits}
    assert returned <= trace.calls[0].granted and trace.calls[0].asked == frozenset().union(*(c["vrids"] for c in calls))


_ADMISSION = {"check_access", "filter_accessible_virtual_record_ids"}
_SHADOW = ("_submit_shadow", "check")   # the shadow comparator's own check: isolated by design


def _attr(node: ast.AST) -> str | None:
    return getattr(node.func, "attr", None) if isinstance(node, ast.Call) else None


def _own(fn: ast.AST) -> Iterator[ast.AST]:
    """The nodes of ``fn`` outside any function nested in it."""
    for child in ast.iter_child_nodes(fn):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            yield child
            yield from _own(child)


def _admission_sites(tree: ast.Module) -> Iterator[tuple[tuple[str, ...], ast.AST, ast.Call]]:
    """(function path, function, call) for every hit-admission graph call, attributed to its innermost function."""
    def walk(node: ast.AST, path: tuple[str, ...]) -> Iterator[tuple[tuple[str, ...], ast.AST, ast.Call]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = (*path, child.name)
                for n in _own(child):
                    if _attr(n) in _ADMISSION:
                        yield inner, child, n
                yield from walk(child, inner)
            else:
                yield from walk(child, path)
    yield from walk(tree, ())


def _later_in_block(fn: ast.AST, target: ast.AST) -> list[ast.AST]:
    """The statements that run after the one holding ``target`` in its block (and a ``try``'s ``else`` after its body)."""
    for node in [fn, *_own(fn)]:
        for name in ("body", "orelse", "finalbody", "handlers"):
            block = getattr(node, name, None)
            if not isinstance(block, list):
                continue
            for i, stmt in enumerate(block):
                if any(n is target for n in [stmt, *_own(stmt)]):
                    nested = _later_in_block(stmt, target) if stmt is not target else []
                    if nested:
                        return nested
                    after = list(block[i + 1:])
                    if isinstance(node, ast.Try) and name == "body":
                        after = list(node.orelse) + after
                    return after
    return []


_BLOCKS = ("body", "orelse", "finalbody", "handlers")


def _statement_of(fn: ast.AST, target: ast.AST) -> ast.AST:
    """The innermost statement of ``fn`` that holds ``target``."""
    found: ast.AST = fn
    for node in _own(fn):
        if isinstance(node, ast.stmt) and any(n is target for n in _expression_nodes(node)):
            found = node
    return found


def _expression_nodes(stmt: ast.AST) -> Iterator[ast.AST]:
    """The nodes of ``stmt`` itself, not those of the blocks it holds (an ``if``'s test, not its body)."""
    for name, value in ast.iter_fields(stmt):
        if name in _BLOCKS:
            continue
        for child in value if isinstance(value, list) else [value]:
            if isinstance(child, ast.AST) and not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                yield child
                yield from _own(child)


def _noted_on_its_success_path(fn: ast.AST, call: ast.Call) -> bool:
    """A ``note_access_check`` statement runs after ``call`` whenever ``call`` returns: it is a plain statement among the
    ones that follow it, and nothing before it can leave (a ``return``, ``raise``, ``break`` or ``continue``, even under an
    ``if``) or makes another admission call (whose note it would be). A note under an ``if``, in a nested function or
    after a way out does not count, nor does one after a statement that makes a second admission call beside ``call``."""
    if any(_attr(n) in _ADMISSION and n is not call for n in _expression_nodes(_statement_of(fn, call))):
        return False
    for stmt in _later_in_block(fn, call):
        if isinstance(stmt, ast.Expr) and _attr(stmt.value) == "note_access_check":
            return True
        for node in [stmt, *_own(stmt)]:
            if isinstance(node, (ast.Return, ast.Raise, ast.Break, ast.Continue)) or _attr(node) in _ADMISSION:
                return False
    return False


def _unrecorded_sites(tree: ast.Module) -> tuple[int, list[tuple[str, int, str, str]]]:
    """(sites found, offenders) over every hit-admission call in the module: each must be awaited through
    ``watch_check`` and followed on its success path by its own note. Every site counts, whichever entry reaches it
    (``search_with_filters``, ``search_lexical``, a helper)."""
    parents = {id(c): p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    offenders, seen = [], 0
    for path, fn, call in _admission_sites(tree):
        if path[-2:] == _SHADOW:
            continue
        seen += 1
        parent = parents.get(id(call))
        watched = _attr(parent) == "watch_check" and bool(parent.args) and parent.args[0] is call
        noted = _noted_on_its_success_path(fn, call)
        if not (watched and noted):
            offenders.append((".".join(path), call.lineno, "watched" if watched else "not watched", "noted" if noted else "no note"))
    return seen, offenders


def test_every_hit_admission_check_is_watched_and_has_its_own_note() -> None:
    """Each hit-admission graph call in ``retrieval_service.py`` is awaited through ``watch_check`` (so a check that raises
    is traced) and is followed, on its success path in its own function, by a ``note_access_check`` of its answer. A new
    call that does not fails here: add both, or allow it by function path in ``_SHADOW``'s place with a reason. However
    many search paths the module has, it has at least one such call."""
    seen, offenders = _unrecorded_sites(ast.parse(pathlib.Path(mod.__file__).read_text()))
    assert seen >= 1, "the scan found no hit-admission call: it no longer matches the module"
    assert offenders == []


def test_the_static_check_finds_an_unrecorded_site_in_any_function_of_the_module() -> None:
    tree = ast.parse(
        "class S:\n"
        "    async def search_with_filters(self):\n"
        "        out = await search_trace.watch_check(self.graph_provider.check_access())\n"
        "        search_trace.note_access_check([], [])\n"
        "        return out\n"
        "    async def search_lexical(self):\n"
        "        return await search_trace.watch_check(self.graph_provider.check_access())\n"
        "    async def _helper(self):\n"
        "        return await self.graph_provider.filter_accessible_virtual_record_ids()\n"
    )
    seen, offenders = _unrecorded_sites(tree)
    assert seen == 3
    assert [(path, watched, note) for path, _line, watched, note in offenders] == [
        ("search_lexical", "watched", "no note"), ("_helper", "not watched", "no note"),
    ]


@pytest.mark.parametrize(("body", "noted"), [
    ("    def cb():\n        note_access_check([], [])\n    out = await check_access()\n    return out\n", False),
    ("    out = await check_access()\n    if False:\n        note_access_check([], [])\n    return out\n", False),
    ("    out = await check_access()\n    return out\n    note_access_check([], [])\n", False),
    ("    try:\n        out = await check_access()\n    except E:\n        note_access_check([], [])\n    return out\n", False),
    ("    out = await check_access()\n    if skip:\n        return out\n    note_access_check([], [])\n", False),
    ("    out = await check_access()\n    for x in y:\n        if x:\n            raise E\n    note_access_check([], [])\n", False),
    ("    out = await check_access()\n    note_access_check([], [])\n    return out\n", True),
    ("    try:\n        out = await check_access()\n    except E:\n        out = None\n    else:\n        note_access_check([], [])\n", True),
    ("    if x:\n        out = await check_access()\n        note_access_check([], [])\n", True),
])
def test_the_static_check_counts_only_a_note_on_the_success_path(body: str, noted: bool) -> None:
    body = body.replace("check_access()", "self.graph_provider.check_access()").replace("note_", "search_trace.note_")
    tree = ast.parse("async def f(self):\n" + body)
    ((_path, fn, call),) = list(_admission_sites(tree))
    assert _noted_on_its_success_path(fn, call) is noted


def test_two_checks_in_one_statement_do_not_share_a_note() -> None:
    tree = ast.parse(
        "async def f(self):\n"
        "    a, b = await asyncio.gather(self.graph_provider.check_access(), self.graph_provider.check_access())\n"
        "    search_trace.note_access_check([], [])\n"
    )
    first, second = list(_admission_sites(tree))
    assert not _noted_on_its_success_path(first[1], first[2])
    assert not _noted_on_its_success_path(second[1], second[2])


def test_the_static_check_pairs_one_note_with_one_call() -> None:
    tree = ast.parse(
        "async def f(self):\n"
        "    a = await self.graph_provider.check_access()\n"
        "    b = await self.graph_provider.check_access()\n"
        "    search_trace.note_access_check([], [])\n"
    )
    first, second = list(_admission_sites(tree))
    assert not _noted_on_its_success_path(first[1], first[2]), "the second call's note does not cover the first"
    assert _noted_on_its_success_path(second[1], second[2])


# ---- the delegated caller and published hits are OSS-only paths (see test_search_trace_publications.py) -----------------
@pytest.mark.skipif(not HAS_CALLER_CHECK, reason="this tree has no delegated-caller check yet")
def test_the_delegated_callers_check_is_noted_in_the_source() -> None:
    src = pathlib.Path(mod.__file__).read_text()
    assert 'via="caller"' in src


# ---- isolation ---------------------------------------------------------------------------------------------------------
async def test_spawn_in_request_siblings_record_and_a_detached_task_does_not() -> None:
    corpus = fx._corpus(21, records=400)
    rnd = random.Random(21)
    worlds = []
    for share in (0.9, 0.5, 0.3):
        readable = set(rnd.sample(corpus.vrids, int(len(corpus.vrids) * share)))
        worlds.append((_svc(corpus, readable)[0], readable))
    with search_trace.recording() as trace:
        sib = [spawn_in_request(s.search_with_filters(["q"], "alice", fx.ORG, limit=4 + i)) for i, (s, _r) in enumerate(worlds)]
        det = spawn_detached(worlds[0][0].search_with_filters(["q"], "alice", fx.ORG, limit=9), name="trace-test")
        await asyncio.gather(*sib, det)
    assert len(trace.calls) == 3
    for call in trace.calls:
        assert call.checks and any(call.granted == call.asked & r for _s, r in worlds)


async def test_many_concurrent_searches_do_not_bleed() -> None:
    corpus = fx._corpus(31, records=600)
    rnd = random.Random(31)
    jobs = []
    for i in range(24):
        readable = set(rnd.sample(corpus.vrids, rnd.randint(5, 590)))
        jobs.append((_svc(corpus, readable, containers=bool(i % 2))[0], readable, 3 + i))
    with search_trace.recording() as trace:
        await asyncio.gather(*(s.search_with_filters(["q"], f"u{n}", fx.ORG, limit=n) for s, _r, n in jobs))
    assert len(trace.calls) == len(jobs)
    for call in trace.calls:
        assert any(call.granted == call.asked & r for _s, r, _n in jobs) and call.path is not None and call.checks


async def test_nested_recordings_and_a_failure_inside_a_search() -> None:
    corpus, readable = _world(0.75, seed=41, records=200)
    svc, graph = _svc(corpus, readable)
    with search_trace.recording() as outer:
        await svc.search_with_filters(["q"], "alice", fx.ORG, limit=3)
        with search_trace.recording() as inner:
            await svc.search_with_filters(["q"], "alice", fx.ORG, limit=5)
        assert len(inner.calls) == 1 and len(outer.calls) == 1
        real = graph.check_access.side_effect
        graph.check_access.side_effect = RuntimeError("boom")
        await svc.search_with_filters(["q"], "alice", fx.ORG, limit=4)      # the search reports it; it does not raise
        graph.check_access.side_effect = real
        assert search_trace._call.get() is None, "the failed call's trace must not stay current"
    assert not search_trace.active() and search_trace._call.get() is None


async def test_an_exception_out_of_the_recording_block_resets() -> None:
    with pytest.raises(ValueError, match="x"), search_trace.recording():
        raise ValueError("x")
    assert not search_trace.active()


async def test_isolated_inside_a_traced_call_returns_to_the_same_call() -> None:
    with search_trace.recording() as trace, search_trace._call_scope() as mine:
        search_trace.note_access_check(["a"], ["a"])
        with search_trace.isolated():
            search_trace.note_access_check(["b"], ["b"])
        search_trace.note_access_check(["c"], [])
    assert [c.asked for c in mine.checks] == [{"a"}, {"c"}] and trace.calls == [mine]


async def test_an_orphan_note_does_not_merge_into_the_next_search() -> None:
    corpus, readable = _world(1.0, seed=51, records=100)
    svc, _ = _svc(corpus, readable)
    with search_trace.recording() as trace:
        search_trace.note_access_check(["zz"], ["zz"])
        await svc.search_with_filters(["q"], "alice", fx.ORG, limit=3)
        search_trace.note_access_check(["yy"], [])
    assert len(trace.calls) == 2
    assert not {"zz", "yy"} & trace.calls[1].asked
    assert trace.calls[0].asked == {"zz", "yy"}


def test_a_recording_closed_in_another_context_is_inert_where_it_was_entered() -> None:
    """Entered in one context and closed in another (an async generator finalised elsewhere): the variable cannot be reset
    where it was set, so the recorder is marked closed and every later note and search there ignores it."""
    ctx = contextvars.copy_context()
    cm = search_trace.recording()
    trace = ctx.run(cm.__enter__)
    assert ctx.run(search_trace.active) is True
    cm.__exit__(None, None, None)
    assert ctx.run(search_trace.active) is False and trace.closed

    def note() -> None:
        search_trace.note_access_check(["a"], ["a"])

    ctx.run(note)
    assert trace.calls == []


async def test_the_trace_adds_no_log_line_and_nothing_to_the_response(caplog: pytest.LogCaptureFixture) -> None:
    import logging
    corpus = fx._corpus(61, records=300)
    readable = set(random.Random(61).sample(corpus.vrids, 30))
    caplog.set_level(logging.DEBUG)

    async def run(traced: bool) -> tuple[dict, list[tuple[str, int, str]]]:
        mod._user_cache.clear()
        mod.narrow_access_memo.clear()
        svc, _ = _svc(corpus, readable)
        svc.logger = logging.getLogger("trace.test")
        start = len(caplog.records)
        if traced:
            with search_trace.recording():
                out = await svc.search_with_filters(["q"], "alice", fx.ORG, limit=5)
        else:
            out = await svc.search_with_filters(["q"], "alice", fx.ORG, limit=5)
        return out, [(r.name, r.levelno, r.getMessage()) for r in caplog.records[start:]]

    plain, plain_logs = await run(False)
    traced, traced_logs = await run(True)
    assert traced == plain and traced_logs == plain_logs


# ---- round 3: failed checks everywhere, restore semantics, candidates_path, lexical as its own call ------------------------
async def test_a_failed_record_id_check_is_unavailable_and_so_is_a_failed_hit_check_behind_a_served_page() -> None:
    corpus, readable = _world(1.0)
    svc, graph = _svc(corpus, readable, containers=False)
    graph.check_access.side_effect = PermissionVerificationUnavailableError("graph down")
    with search_trace.recording() as trace:
        await svc.search_with_filters(["q"], "alice", fx.ORG, limit=5)
    call = trace.last
    assert call is not None and call.unavailable and call.checks[0].form == "node" and call.granted == frozenset()


@pytest.mark.parametrize("seed", [130771, 64009, 250311])
async def test_a_check_that_raised_leaves_a_mark_even_when_the_page_is_served(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """A narrow replacement or a diversity candidate check can fail while the container page is still served: the search
    then decided without it, and the trace must say so (``unavailable``)."""
    rnd = random.Random(seed)
    served_failed = unmarked = 0
    for _ in range(80):
        corpus = fx._corpus(rnd.randrange(10**6), records=rnd.choice((240, 900, 2000)))
        readable = set(rnd.sample(corpus.vrids, max(1, int(len(corpus.vrids) * rnd.choice((0.8, 0.3, 0.1, 0.02))))))
        div = rnd.random() < 0.6
        monkeypatch.setenv("SEARCH_SOURCE_DIVERSITY", "true" if div else "false")
        monkeypatch.setenv("SEARCH_NARROW_ACCESS_FALLBACK", "1")
        mod.narrow_access_memo.clear()
        mod._user_cache.clear()
        svc, graph = _svc(corpus, readable, containers=rnd.random() < 0.7)
        inner = graph.check_access.side_effect
        failed: list[bool] = []

        async def flaky(user_key: str, org_id: str, _inner: object = inner, _failed: list = failed, **kw: object) -> object:
            if rnd.random() < 0.3:
                _failed.append(True)
                raise PermissionVerificationUnavailableError("flaky")
            return await _inner(user_key, org_id, **kw)  # type: ignore[operator]

        graph.check_access.side_effect = flaky
        with search_trace.recording() as trace:
            out = await svc.search_with_filters(["q"], "alice", fx.ORG, limit=rnd.choice((3, 5, 10)), knowledge_search=div)
        if failed and out.get("searchResults"):
            served_failed += 1
            unmarked += not (trace.last and trace.last.unavailable)
    assert served_failed, "no search was served after a failed check: the test is vacuous"
    assert unmarked == 0, f"{unmarked}/{served_failed} served searches had a failed check the trace did not mark"


def test_a_recording_closed_from_another_context_does_not_switch_off_the_closing_context() -> None:
    a = contextvars.copy_context()
    cm = search_trace.recording()
    trace_a = a.run(cm.__enter__)

    def in_b() -> tuple[bool, search_trace.SearchTrace]:
        with search_trace.recording() as trace_b:
            cm.__exit__(None, None, None)
            still = search_trace.active()
            search_trace.note_access_check(["x"], ["x"])
        return still, trace_b

    still, trace_b = contextvars.copy_context().run(in_b)
    assert trace_a.closed and a.run(search_trace.active) is False
    assert still is True and trace_b.calls[0].asked == {"x"}


def test_an_inner_recording_closed_from_another_context_resumes_the_outer_one_where_it_was_entered() -> None:
    a = contextvars.copy_context()
    outer_cm, inner_cm = search_trace.recording(), search_trace.recording()

    def enter() -> tuple[search_trace.SearchTrace, search_trace.CallTrace, search_trace.SearchTrace]:
        outer = outer_cm.__enter__()
        scope = search_trace._call_scope()
        mine = scope.__enter__()
        return outer, mine, inner_cm.__enter__()

    outer, mine, inner = a.run(enter)

    def in_b() -> tuple[bool, search_trace.SearchTrace]:
        with search_trace.recording() as trace_b:
            inner_cm.__exit__(None, None, None)
            search_trace.note_access_check(["b"], ["b"])
        return search_trace.active(), trace_b

    b_active_after, trace_b = contextvars.copy_context().run(in_b)
    assert inner.closed and not outer.closed
    assert [c.asked for call in trace_b.calls for c in call.checks] == [{"b"}], "the closing context keeps its own binding"
    assert b_active_after is False

    a.run(search_trace.note_access_check, ["a"], ["a"])
    assert a.run(search_trace.active) is True
    assert [c.asked for c in mine.checks] == [{"a"}], "the note goes to the outer recording's call, as before the inner one"
    assert outer.calls == [mine] and inner.calls == []
    a.run(outer_cm.__exit__, None, None, None)
    assert a.run(search_trace.active) is False


async def test_a_container_check_that_raises_any_error_is_traced_once() -> None:
    corpus, readable = _world(0.75, seed=41, records=200)
    svc, graph = _svc(corpus, readable)
    graph.check_access.side_effect = RuntimeError("boom")
    with search_trace.recording() as trace:
        out = await svc.search_with_filters(["q"], "alice", fx.ORG, limit=4)
    (row,) = trace.last.checks
    assert row.unavailable and row.asked and row.granted == frozenset()
    assert not out.get("searchResults")


async def test_a_container_check_that_is_unavailable_is_traced_once() -> None:
    corpus, readable = _world(0.75, seed=41, records=200)
    svc, graph = _svc(corpus, readable)
    graph.check_access.side_effect = PermissionVerificationUnavailableError("graph down")
    with search_trace.recording() as trace:
        await svc.search_with_filters(["q"], "alice", fx.ORG, limit=4)
    assert [c.unavailable for c in trace.last.checks] == [True]


def test_a_phase_closed_from_another_context_leaves_this_contexts_phase_alone() -> None:
    a = contextvars.copy_context()
    cm = search_trace.phase(search_trace.CANDIDATES)
    a.run(cm.__enter__)
    cm.__exit__(None, None, None)
    with search_trace.recording() as trace:
        search_trace.note_access_check(["p"], ["p"])
    assert search_trace._phase.get() == search_trace.PAGE and trace.last.granted == {"p"}


async def test_in_phase_is_a_plain_call_when_not_recording() -> None:
    seen: list[str] = []

    @search_trace.in_phase(search_trace.CANDIDATES)
    async def fn() -> None:
        seen.append(search_trace._phase.get())

    await fn()
    with search_trace.recording():
        await fn()
    assert seen == [search_trace.PAGE, search_trace.CANDIDATES]


async def test_each_lexical_search_is_a_call_of_its_own_and_notes_each_branch() -> None:
    corpus, readable = _world(1.0)
    # record-id branch (the hit check) and container branch (filter_accessible_virtual_record_ids)
    svc_ids, _ = _svc(corpus, readable, containers=False)
    svc_cont, graph = _svc(corpus, readable, containers=True)
    graph.filter_accessible_virtual_record_ids = AsyncMock(return_value={v: f"rec-{v}" for v in readable})

    with search_trace.recording() as trace:
        await svc_ids.search_lexical(["q"], "alice", fx.ORG, limit=10)
        await svc_cont.search_lexical(["q"], "alice", fx.ORG, limit=10)
        await svc_cont.search_lexical(["q"], "alice", fx.ORG, limit=10)

    assert len(trace.calls) == 3, "each lexical search is its own traced call"
    assert [c.path for c in trace.calls] == ["record_id", "container", "container"]
    assert all(c.collections == ("records",) for c in trace.calls)
    assert [c.checks[0].form for c in trace.calls] == ["node", "vrid", "vrid"]
    assert all(c.granted <= readable and c.granted for c in trace.calls)


async def test_a_lexical_search_with_nothing_returned_notes_no_check() -> None:
    corpus, readable = _world(0.6)
    svc, graph = _svc(corpus, readable, containers=True)
    svc.vector_db_service.points = []
    graph.filter_accessible_virtual_record_ids = AsyncMock(return_value={})
    with search_trace.recording() as trace:
        await svc.search_lexical(["q"], "alice", fx.ORG, limit=10)
    assert all(not c.checks for c in trace.calls)
