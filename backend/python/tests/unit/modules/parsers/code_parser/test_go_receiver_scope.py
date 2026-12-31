"""A Go receiver is typed by the declaration that reaches it, block by block, never by another function's
same-named parameter (`func users(r *http.Request)` does not type `r := gin.Default()` in `main`). A value from a
plain function call is marked `=F()` / `=pkg.F()`, which the builder types from F's declared result
(test_go_packages.py)."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import parse_code

CALLS = RecordRelations.CALLS.value


def _types(source: bytes) -> list[tuple[str, str, str | None]]:
    return [(f.receiver, f.to_name, f.receiver_type) for f in parse_code(source, "go").pending
            if f.relation == CALLS and f.is_member_call]


@pytest.mark.parametrize(("source", "expected"), [
    pytest.param(b"package main\nfunc users(w http.ResponseWriter, r *http.Request) { r.Context() }\n"
                 b"func main() { r := gin.Default(); r.GET(\"/x\", h) }\n",
                 [("r", "Context", "http.Request"), ("gin", "Default", None), ("r", "GET", "=gin.Default()")], id="param-leaks-to-:="),
    pytest.param(b"package main\nfunc main() { r := gin.Default(); r.GET(\"/x\", h) }\n"
                 b"func users(w http.ResponseWriter, r *http.Request) { r.Context() }\n",
                 [("gin", "Default", None), ("r", "GET", "=gin.Default()"), ("r", "Context", "http.Request")], id="order-free"),
    pytest.param(b"package main\nfunc users(r *http.Request) { r.Context() }\nfunc main() { var r = gin.Default(); r.GET(\"/x\", h) }\n",
                 [("r", "Context", "http.Request"), ("gin", "Default", None), ("r", "GET", "=gin.Default()")], id="untyped-var"),
    pytest.param(b"package main\nfunc f(r *http.Request) { r.Context() }\nfunc g(rs []R) { for _, r := range rs { r.Run() } }\n",
                 [("r", "Context", "http.Request"), ("r", "Run", "=")], id="range"),
    pytest.param(b"package main\nfunc (c *Context) JSON() { c.Render() }\nfunc other() { c := cfg(); c.Load() }\n",
                 [("c", "Render", "Context"), ("c", "Load", "=cfg()")], id="method-receiver"),
    pytest.param(b"package main\nfunc main() { r := gin.Default(); http.HandleFunc(\"/\", func(w http.ResponseWriter, "
                 b"r *http.Request) { r.Context() }); r.GET(\"/x\", h) }\n",
                 [("gin", "Default", None), ("http", "HandleFunc", None), ("r", "Context", "http.Request"),
                  ("r", "GET", "=gin.Default()")], id="closure-param"),
    pytest.param(b"package main\nfunc (r *Reflector) list() { select { case r := <-ch: panic(r) }; r.syncWith() }\n",
                 [("r", "syncWith", "Reflector")], id="case-scope-ends"),
    pytest.param(b"package main\nfunc (c *Client) f() { { c := &Conf{}; c.Load() }; c.Do() }\n",
                 [("c", "Load", "Conf"), ("c", "Do", "Client")], id="block-shadow-literal"),
    pytest.param(b"package main\nfunc (c *Client) f() { if c := other(); c.ok() { c.Run() }; c.Do() }\n",
                 [("c", "ok", "=other()"), ("c", "Run", "=other()"), ("c", "Do", "Client")], id="if-initializer"),
    pytest.param(b"package main\nfunc f(c *Client) { c, err := c.Clone(); c.Do(); _ = err }\n",
                 [("c", "Clone", "Client"), ("c", "Do", "Client")], id="multi-:=-reuses-param"),
    pytest.param(b"package main\nvar client *Client\nfunc f() { client.Do() }\n",
                 [("client", "Do", "Client")], id="package-var"),
    pytest.param(b"package main\nfunc f(url *url.URL) { url.Port() }\nfunc g() { url.Parse(\"x\") }\n",
                 [("url", "Port", "url.URL"), ("url", "Parse", None)], id="package-name-not-param"),
])
def test_a_go_receiver_is_typed_by_the_declaration_that_reaches_it(source: bytes, expected: list) -> None:
    assert _types(source) == expected


P = b"package m\n"


@pytest.mark.parametrize(("source", "expected"), [
    pytest.param(P + b"type T struct{}\nfunc NewT() *T { return nil }\nfunc f() { x := NewT(); x.Run() }\n",
                 [("x", "Run", "=NewT()")], id="ctor-same-file"),
    pytest.param(P + b"func NewT() (*T, error) { return nil, nil }\nfunc f() { x, err := NewT(); x.Run(); _ = err }\n",
                 [("x", "Run", "=NewT()")], id="ctor-with-error"),
    pytest.param(P + b"func two() (A, *B) { return A{}, nil }\nfunc f() { _, y := two(); y.Run() }\n",
                 [("y", "Run", "=two()#1")], id="second-result"),
    pytest.param(P + b"func one() *A { return nil }\nfunc f() { a, b := one(); b.Run(); a.Go() }\n",
                 [("b", "Run", "=one()#1"), ("a", "Go", "=one()")], id="more-names-than-results"),
    pytest.param(P + b"func f() { s := fmt.Sprintf(\"x\"); s.Len() }\n",
                 [("fmt", "Sprintf", None), ("s", "Len", "=fmt.Sprintf()")], id="package-call"),
    pytest.param(P + b"func f() { x := T{}; x.A(); y := &pkg.U{}; y.B(); z := new(V); z.C() }\n",
                 [("x", "A", "T"), ("y", "B", "pkg.U"), ("z", "C", "V")], id="literals"),
    pytest.param(P + b"func f() { var x = NewT(); x.Run() }\n", [("x", "Run", "=NewT()")], id="var-from-call"),
    pytest.param(P + b"var x = NewT()\nfunc f() { x.Run() }\n", [("x", "Run", "=NewT()")], id="package-var-from-call"),
    pytest.param(P + b"var (\n\ta *A\n\tb = &B{}\n)\nfunc f() { a.Run(); b.Go() }\n",
                 [("a", "Run", "A"), ("b", "Go", "B")], id="grouped-package-vars"),
    pytest.param(P + b"func g(x *Other) { x.Go() }\nfunc f() { x := NewT(); x.Run() }\n",
                 [("x", "Go", "Other"), ("x", "Run", "=NewT()")], id="ctor-beats-other-param"),
    pytest.param(P + b"func newT() *T { return nil }\nfunc f() { newT := func() *U { return nil }; x := newT(); x.Run() }\n",
                 [("x", "Run", "=")], id="local-func-shadows-package-func"),
    pytest.param(P + b"func f(store *S) { s := store.New(); s.Get() }\n",
                 [("store", "New", "S"), ("s", "Get", "=")], id="local-shadows-package-alias"),
    pytest.param(P + b"func (c *Client) f() { { c.Do(); c := &Conf{}; c.Load() } }\n",
                 [("c", "Do", "Client"), ("c", "Load", "Conf")], id="use-before-declaration"),
    pytest.param(P + b"func f(r *Req, rs []X) { for _, r := range rs { r.Run() }; r.Ctx() }\n",
                 [("r", "Run", "="), ("r", "Ctx", "Req")], id="range-shadows-param"),
    pytest.param(P + b"func f() (c *Client) { c.Do(); return }\n", [("c", "Do", "Client")], id="named-result"),
    pytest.param(P + b"func f(v *A, x any) { switch v := x.(type) { case *B: v.M() }; v.N() }\n",
                 [("v", "M", "="), ("v", "N", "A")], id="type-switch-alias"),
    pytest.param(P + b"func f(i *A) { for i := 0; i < 3; i++ { i.M() }; i.N() }\n",
                 [("i", "M", "="), ("i", "N", "A")], id="for-initializer"),
    pytest.param(P + b"func f(c *Client) { run := func() { c.Do() }; run() }\n", [("c", "Do", "Client")], id="closure-capture"),
    pytest.param(P + b"func (rt *RT) f() { rt.rt.RoundTrip() }\nfunc g() { mk().Run() }\n",
                 [("rt", "RoundTrip", "RT"), ("mk()", "Run", None)], id="chained-receiver-keeps-file-table"),
])
def test_a_go_value_from_a_call_or_literal_is_typed(source: bytes, expected: list) -> None:
    assert _types(source) == expected


def test_the_type_table_records_each_functions_first_named_result() -> None:
    table = parse_code(P + b"func NewT() (*T, error) { return nil, nil }\nfunc NewI() Iface { return nil }\n"
                           b"func Ptr[T any](v T) *T { return &v }\nfunc Count() int { return 0 }\n"
                           b"func List() []*T { return nil }\nfunc (c *C) Clone() *C { return c }\n"
                           b"func Q() pkg.Q { return pkg.Q{} }\nfunc two() (a, b A, c *B) { return }\n", "go").type_table
    assert {k: v for k, v in table.items() if "()" in k} == {"NewT()": "T", "NewI()": "Iface", "Q()": "pkg.Q",
                                                                 "two()": "A", "two()#1": "A", "two()#2": "B"}


@pytest.mark.parametrize(("source", "expected"), [
    # A redeclaring `c, err :=` reads the outer `c` on its own right-hand side.
    pytest.param(b"package p\nfunc f(c *Client) { if true { c, err := c.Clone(); _ = err; c.Do() } }\n",
                 [("c", "Clone", "Client"), ("c", "Do", "=")], id="redeclare-reads-outer"),
    # `for _, v = range` assigns, it does not redeclare: v keeps its declared type.
    pytest.param(b"package p\nfunc f(v *P, vs []P) { for _, v = range vs { v.M() } }\n",
                 [("v", "M", "P")], id="range-assignment"),
    # `A` is a local closure here, not the file's func A() *T.
    pytest.param(b"package p\nfunc A() *T { return nil }\nfunc f() { A := func() *U { return nil }; A().M() }\n",
                 [("A()", "M", None)], id="shadowed-callee-chain"),
])
def test_a_redeclared_assigned_or_shadowed_name_keeps_the_right_type(source: bytes, expected: list) -> None:
    assert _types(source) == expected


@pytest.mark.parametrize(("source", "expected"), [
    # A local `type T = U` shadows the package's T: the literal says nothing of which Run.
    pytest.param(b"package p\nfunc f() { type T = U; x := T{}; x.Run() }\n", [("x", "Run", "=")], id="local-type-alias"),
    pytest.param(b"package p\nfunc f() { type T struct{}; var x T; x.Run() }\n", [("x", "Run", "=")], id="local-type-written"),
    pytest.param(b"package p\nfunc f() { x := T{}; x.Run() }\n", [("x", "Run", "T")], id="package-type-literal"),
    # Any spacing before `:=` declares the loop's own c.
    pytest.param(b"package p\nfunc f(vs []*U) { c := &T{}; for _, c     := range vs { c.Run() } }\n",
                 [("c", "Run", "=")], id="range-wide-spacing"),
    # A grouped `var (..)` sees its earlier specs: the local New shadows the package's.
    pytest.param(b"package p\nfunc New() *T { return nil }\nfunc f() { var (\n New = func() *U { return nil }\n x = New()\n)\n"
                 b" x.Run() }\n", [("x", "Run", "=")], id="grouped-var-sees-earlier-spec"),
    pytest.param(b"package p\nfunc New() *T { return nil }\nfunc f() { var (\n x = New()\n New = 1\n)\n x.Run() }\n",
                 [("x", "Run", "=New()")], id="grouped-var-not-later-spec"),
    # A range variable named like an imported package is bound, not the package.
    pytest.param(b"package p\nimport \"example.org/client\"\nfunc f(values []*Client) { for _, client := range values "
                 b"{ client.Do() } }\n", [("client", "Do", "=")], id="range-shadows-import"),
    # A package-level `var New` (a `package p_test` file beside p's func New) is a function value, never p's New.
    pytest.param(b"package p_test\nvar New = func() *U { return nil }\nfunc f() { x := New(); x.Run() }\n",
                 [("x", "Run", "=")], id="package-var-function-value"),
    pytest.param(b"package p_test\nfunc f() { x := New(); x.Run() }\nvar (\n New = func() *U { return nil }\n)\n",
                 [("x", "Run", "=")], id="package-var-declared-after-use"),
])
def test_a_local_type_spacing_grouped_spec_or_import_shadow(source: bytes, expected: list) -> None:
    assert _types(source) == expected
