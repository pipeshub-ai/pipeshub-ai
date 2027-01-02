"""Go calls resolve through package imports and receiver types (B1 client-go)."""
from collections.abc import Awaitable, Callable

import pytest

from app.config.constants.arangodb import RecordRelations

from .test_import_binding import _build, _targets

CALLS = RecordRelations.CALLS.value
MOD = b"module example.com/app\n"


@pytest.fixture
def go_repo(graph, index_file) -> Callable[[dict[str, bytes]], Awaitable[None]]:
    async def _repo(files: dict[str, bytes]) -> None:
        graph.code_files["gomod"] = "go.mod"
        for i, (path, source) in enumerate(files.items()):
            await index_file(f"r{i}", path, source, "go")
    return _repo


@pytest.mark.asyncio
async def test_a_package_qualified_call_resolves_through_the_import(graph, go_repo) -> None:
    await go_repo({
        "cache/memory/a.go": b"package memory\n\nfunc New() int { return 1 }\n",
        "cache/disk/b.go": b'package disk\n\nimport "example.com/app/cache/memory"\n\n'
                           b"func Open() int { return memory.New() }\n",
        # Same name elsewhere: without the import it would be ambiguous.
        "other/c.go": b"package other\n\nfunc New() int { return 2 }\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "cache/disk/b.go") == {"cache/memory/a.go::function:New"}


@pytest.mark.asyncio
async def test_an_external_import_never_lands_on_a_repo_folder_with_its_tail(graph, go_repo) -> None:
    await go_repo({
        "typed/core/v1/pod.go": b"package v1\n\nfunc NewPod() int { return 1 }\n",
        "typed/core/v1/svc.go": b"package v1\n\nfunc NewSvc() int { return 1 }\n",
        "apps/a.go": b'package apps\n\nimport (\n\t"example.com/app/typed/core/v1"\n)\n\n'
                     b"func A() int { return v1.NewSvc() }\n",
        "apps/b.go": b'package apps\n\nimport (\n\tcorev1 "k8s.io/api/core/v1"\n)\n\n'
                     b"func B() int { return corev1.NewPod() }\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "apps/a.go") == {"typed/core/v1/svc.go::function:NewSvc"}
    assert _targets(graph, CALLS, "apps/b.go") == set()


@pytest.mark.asyncio
async def test_a_bare_call_is_never_a_method_or_a_builtin(graph, go_repo) -> None:
    await go_repo({
        "jp/node.go": b"package jp\n\ntype List struct{}\n\nfunc (l *List) append(n int) {}\n",
        "app/main.go": b"package app\n\nfunc Run(xs []int) []int { return append(xs, 1) }\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "app/main.go") == set()


@pytest.mark.asyncio
async def test_a_receiver_is_typed_by_its_own_method_not_the_file(graph, go_repo) -> None:
    # One file reuses `c` for two receiver types; the file-wide table drops it.
    await go_repo({
        "rest/c.go": b"package rest\n\ntype Client struct{}\ntype Config struct{}\n\n"
                     b"func (c *Client) Do() int { return 1 }\n"
                     b"func (c *Client) Get() int { return c.Do() }\n"
                     b"func (c *Config) Load() int { return c.Read() }\n"
                     b"func (c *Config) Read() int { return 2 }\n",
        # Another package's `Client`: an unqualified receiver type is this package's.
        "other/c.go": b"package other\n\ntype Client struct{}\n\nfunc (c *Client) Do() int { return 3 }\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "rest/c.go") == {
        "rest/c.go::method:Client.Do", "rest/c.go::method:Config.Read",
    }


@pytest.mark.asyncio
async def test_a_local_from_a_call_is_typed_by_the_callees_declared_result(graph, go_repo) -> None:
    """`x := NewStore()` takes NewStore's written result type from another file of the package, and
    `pkg.New()` from the imported package; never another function's same-named parameter."""
    await go_repo({
        "cache/store.go": b"package cache\n\ntype Store struct{}\n\nfunc (s *Store) List() int { return 0 }\n\n"
                          b"type Req struct{}\n\nfunc (r *Req) List() int { return 1 }\n",
        "cache/new.go": b"package cache\n\nfunc NewStore() *Store { return nil }\n",
        "cache/use.go": b"package cache\n\nfunc h(x *Req) int { return x.List() }\n\n"
                        b"func f() int { x := NewStore(); return x.List() }\n",
        "app/a.go": b'package app\n\nimport "example.com/app/cache"\n\n'
                    b"func g() int { s := cache.NewStore(); return s.List() }\n",
        # A library constructor: untyped, so another function's `x *cache.Req` gives it no Req.List edge.
        "app/b.go": b'package app\n\nimport (\n\t"example.com/app/cache"\n\t"k8s.io/klog/v2"\n)\n\n'
                    b"func k(x *cache.Req) {}\n\nfunc l(ctx int) { x := klog.FromContext(ctx); x.List() }\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "cache/use.go") == {"cache/store.go::method:Req.List",
                                                      "cache/new.go::function:NewStore",
                                                      "cache/store.go::method:Store.List"}
    assert _targets(graph, CALLS, "app/a.go") == {"cache/new.go::function:NewStore",
                                                  "cache/store.go::method:Store.List"}
    assert _targets(graph, CALLS, "app/b.go") == set()


@pytest.mark.asyncio
async def test_a_call_typed_receiver_whose_callee_is_ambiguous_or_untyped_has_no_edge(graph, go_repo) -> None:
    await go_repo({
        "p/types.go": b"package p\n\ntype Q struct{}\n\nfunc (q *Q) Add() {}\n\ntype R struct{}\n\nfunc (r *R) Add() {}\n",
        "p/b.go": b"package p\n\nfunc NewQ() *Q { return nil }\n\nfunc Ptr[T any](v T) *T { return &v }\n",
        "p/c.go": b"package p\n\nfunc NewQ() *R { return nil }\n",
        # `q *Q` in another function types neither local; with NewQ declared twice, neither Q.Add nor R.Add is right.
        "p/a.go": b"package p\n\nfunc f(q *Q, p *Q) {}\n\nfunc g() { q := NewQ(); q.Add(); p := Ptr(Q{}); p.Add() }\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "p/a.go") == {"p/b.go::function:Ptr"}


@pytest.mark.asyncio
async def test_a_later_result_and_a_test_helper_type_a_local(graph, go_repo) -> None:
    await go_repo({
        "p/types.go": b"package p\n\ntype Q struct{}\n\nfunc (q *Q) Add() {}\n\ntype R struct{}\n\nfunc (r *R) Run() {}\n",
        "p/new.go": b"package p\n\nfunc Pair() (*R, *Q) { return nil, nil }\n",
        "p/helpers_test.go": b"package p\n\nfunc newR() *R { return nil }\n",
        "p/a_test.go": b"package p\n\nfunc TestX() { _, q := Pair(); q.Add(); r := newR(); r.Run() }\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "p/a_test.go") == {"p/new.go::function:Pair", "p/types.go::method:Q.Add",
                                                     "p/helpers_test.go::function:newR", "p/types.go::method:R.Run"}


@pytest.mark.asyncio
async def test_a_method_named_like_the_callee_is_not_the_callee(graph, go_repo) -> None:
    await go_repo({
        "m/t.go": b"package m\n\ntype T struct{}\n\nfunc (t *T) Make() *T { return t }\n\n"
                  b"type U struct{}\n\nfunc (u *U) Go() {}\n",
        "m/f.go": b"package m\n\nfunc Make() *U { return nil }\n",
        "m/a.go": b"package m\n\nfunc g() { u := Make(); u.Go() }\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "m/a.go") == {"m/f.go::function:Make", "m/t.go::method:U.Go"}


_TU = b"package p\n\ntype T struct{}\n\nfunc (t *T) Run() {}\n\ntype U struct{}\n\nfunc (u *U) Run() {}\n"


@pytest.mark.asyncio
async def test_a_local_is_never_typed_by_another_functions_param_in_the_builder(graph, go_repo) -> None:
    # No file-table fallback for Go: `r` in g is a range value, not users' `r *T`.
    await go_repo({"p/t.go": _TU, "p/a.go": b"package p\n\nfunc users(r *T) {}\n\n"
                                            b"func g(rs []int) { for _, r := range rs { r.Run() } }\n"})
    await _build(graph)
    assert _targets(graph, CALLS, "p/a.go") == set()


@pytest.mark.asyncio
async def test_another_folders_test_helper_does_not_type_a_local(graph, go_repo) -> None:
    await go_repo({"p/t.go": _TU,
                   "q/h_test.go": b'package q\n\nimport "example.com/app/p"\n\nfunc newR() *p.T { return nil }\n',
                   "p/a_test.go": b"package p\n\nfunc TestX() { r := newR(); r.Run() }\n"})
    await _build(graph)
    assert "p/t.go::method:T.Run" not in _targets(graph, CALLS, "p/a_test.go")


@pytest.mark.asyncio
async def test_a_dot_imported_callee_in_a_test_file_is_not_the_packages_own(graph, go_repo) -> None:
    # p_test dot-imports q: `New()` is q.New (a *p.U); p's own New (a *p.T) is not in scope by bare name.
    await go_repo({"p/t.go": _TU, "p/n.go": b"package p\n\nfunc New() *T { return nil }\n",
                   "q/n.go": b'package q\n\nimport "example.com/app/p"\n\nfunc New() *p.U { return nil }\n',
                   "p/y_test.go": b'package p_test\n\nimport . "example.com/app/q"\n\n'
                                  b"func TestY() { x := New(); x.Run() }\n"})
    await _build(graph)
    assert "p/t.go::method:T.Run" not in _targets(graph, CALLS, "p/y_test.go")


@pytest.mark.asyncio
async def test_a_dot_import_that_does_not_define_the_callee_keeps_the_packages_own(graph, go_repo) -> None:
    # client-go restmapper/discovery_test.go: `. "k8s.io/client-go/discovery"`, and New is restmapper's own.
    await go_repo({"p/t.go": _TU, "p/n.go": b"package p\n\nfunc New() *T { return nil }\n",
                   "q/n.go": b"package q\n\nfunc Other() int { return 0 }\n",
                   "p/y_test.go": b'package p\n\nimport . "example.com/app/q"\n\n'
                                  b"func TestY() { x := New(); x.Run(); Other() }\n"})
    await _build(graph)
    assert "p/t.go::method:T.Run" in _targets(graph, CALLS, "p/y_test.go")


@pytest.mark.asyncio
async def test_a_method_before_the_callee_in_its_file_does_not_hide_it(graph, go_repo) -> None:
    await go_repo({"p/t.go": _TU,
                   "p/a.go": b"package p\n\nfunc (t *T) Make() *T { return t }\n\nfunc Make() *U { return nil }\n\n"
                             b"func f() { x := Make(); x.Run() }\n"})
    await _build(graph)
    assert "p/t.go::method:U.Run" in _targets(graph, CALLS, "p/a.go")


@pytest.mark.asyncio
async def test_an_outside_dot_import_in_a_test_file_leaves_the_bare_callee_untyped(graph, go_repo) -> None:
    # `. "example.org/external/q"` may define New: the package's own New (a *T) is not known to be the callee.
    await go_repo({"p/t.go": _TU, "p/n.go": b"package p\n\nfunc New() *T { return nil }\n",
                   "p/y_test.go": b'package p_test\n\nimport . "example.org/external/q"\n\n'
                                  b"func TestY() { x := New(); x.Run() }\n"})
    await _build(graph)
    assert "p/t.go::method:T.Run" not in _targets(graph, CALLS, "p/y_test.go")


@pytest.mark.asyncio
async def test_a_range_value_named_like_an_imported_package_is_not_the_package(graph, go_repo) -> None:
    await go_repo({"client/c.go": b"package client\n\nfunc Do() {}\n",
                   "app/a.go": b'package app\n\nimport "example.com/app/client"\n\ntype Client struct{}\n\n'
                               b"func f(values []*Client) { for _, client := range values { client.Do() } }\n"})
    await _build(graph)
    assert "client/c.go::function:Do" not in _targets(graph, CALLS, "app/a.go")
