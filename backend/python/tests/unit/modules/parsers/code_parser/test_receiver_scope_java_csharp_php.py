"""A Java, C# or PHP receiver is typed by the binding that reaches the call, never by another method's
same-named parameter or local (`void f(Request r)` says nothing of `var r = Router.make()` in `g`). A `var x = new T()`
/ `$x = new T()` local is T; a call result is `=this.F()` / `=T.F()` / `=f()` for the builder to type from F's declared
return type; any other untyped binding (a lambda or foreach variable) shadows and leaves the call untyped. A name no
member binds is the enclosing class's field."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import parse_code

CALLS = RecordRelations.CALLS.value


def _types(source: bytes, language: str) -> list[tuple[str, str, str | None]]:
    return [(f.receiver, f.to_name, f.receiver_type) for f in parse_code(source, language).pending
            if f.relation == CALLS and f.is_member_call and f.receiver]


@pytest.mark.parametrize(("source", "expected"), [
    pytest.param(b"class A { void f(Request r) { r.body(); } void g() { var r = Router.make(); r.get(); } }",
                 [("r", "body", "Request"), ("Router", "make", None), ("r", "get", "=Router.make()")], id="param-vs-var-call"),
    pytest.param(b"class A { void f(Request r) { r.body(); } void g() { var r = new Router(); r.get(); } }",
                 [("r", "body", "Request"), ("r", "get", "Router")], id="param-vs-var-new"),
    pytest.param(b"class A { void f() { Request r = req(); r.body(); } void g() { var r = mk(); r.get(); } }",
                 [("r", "body", "Request"), ("r", "get", "=this.mk()")], id="local-vs-local"),
    pytest.param(b"class A { void f(Request r) { r.body(); } void g(List<Router> rs) { rs.forEach(r -> r.get()); } }",
                 [("r", "body", "Request"), ("rs", "forEach", "List"), ("r", "get", None)], id="param-vs-lambda"),
    pytest.param(b"class A { void f(Request r) { r.body(); } void g(List<Router> rs) { for (var r : rs) { r.get(); } } }",
                 [("r", "body", "Request"), ("r", "get", None)], id="param-vs-foreach-var"),
    pytest.param(b"class A { void f(Request e) { e.body(); } void g() { try { x(); } catch (IOException e) "
                 b"{ e.getMessage(); } } }",
                 [("e", "body", "Request"), ("e", "getMessage", "IOException")], id="param-vs-catch"),
    pytest.param(b"class A { Request r; void g() { var r = mk(); r.get(); } void h() { r.body(); } }",
                 [("r", "get", "=this.mk()"), ("r", "body", "Request")], id="field-shadowed-by-local"),
    # Today the Java table keeps one type per name file-wide (no conflict drop): f's own `r` was typed Router.
    pytest.param(b"class A { void f(Request r) { r.body(); } void g(Router r) { r.get(); } }",
                 [("r", "body", "Request"), ("r", "get", "Router")], id="two-params-two-types"),
], )
def test_java(source: bytes, expected: list) -> None:
    assert _types(source, "java") == expected


@pytest.mark.parametrize(("source", "expected"), [
    pytest.param(b"class A { void F(Request r) { r.Body(); } void G() { var r = Router.Make(); r.Get(); } }",
                 [("r", "Body", "Request"), ("Router", "Make", None), ("r", "Get", "=Router.Make()")], id="param-vs-var-call"),
    # Today the two types cancel file-wide: neither call is typed.
    pytest.param(b"class A { void F(Request r) { r.Body(); } void G() { var r = new Router(); r.Get(); } }",
                 [("r", "Body", "Request"), ("r", "Get", "Router")], id="param-vs-var-new"),
    pytest.param(b"class A { void F(Request r) { r.Body(); } void G(List<Router> rs) { rs.ForEach(r => r.Get()); } }",
                 [("r", "Body", "Request"), ("rs", "ForEach", "List`1"), ("r", "Get", None)], id="param-vs-lambda"),
    pytest.param(b"class A { void F(Request r) { r.Body(); } void G(List<Router> rs) { foreach (var r in rs) "
                 b"{ r.Get(); } } }",
                 [("r", "Body", "Request"), ("r", "Get", None)], id="param-vs-foreach-var"),
    pytest.param(b"class A { void F(Request r) { r.Body(); } void G(object o) { if (o is Router r) { r.Get(); } } }",
                 [("r", "Body", "Request"), ("r", "Get", "Router")], id="param-vs-pattern"),
    pytest.param(b"class A { void F(Request r) { r.Body(); } void G() { if (T(out var r)) { r.Get(); } } }",
                 [("r", "Body", "Request"), ("r", "Get", None)], id="param-vs-out-var"),
    pytest.param(b"class A { Request r; void G() { var r = Mk(); r.Get(); } void H() { r.Body(); } }",
                 [("r", "Get", "=this.Mk()"), ("r", "Body", "Request")], id="field-shadowed-by-local"),
])
def test_csharp(source: bytes, expected: list) -> None:
    assert _types(source, "csharp") == expected


@pytest.mark.parametrize(("source", "expected"), [
    pytest.param(b"<?php function f(Request $r) { $r->body(); }\nfunction g() { $r = make_router(); $r->get(); }",
                 [("$r", "body", "Request"), ("$r", "get", "=make_router()")], id="param-vs-assign-call"),
    pytest.param(b"<?php class A { function f(Request $r) { $r->body(); } function g() { $r = Router::make(); "
                 b"$r->get(); } }",
                 [("$r", "body", "Request"), ("Router", "make", None), ("$r", "get", "=Router.make()")], id="param-vs-static-call"),
    pytest.param(b"<?php function f(Request $r) { $r->body(); }\nfunction g($rs) { foreach ($rs as $r) { $r->get(); } }",
                 [("$r", "body", "Request"), ("$r", "get", None)], id="param-vs-foreach"),
    pytest.param(b"<?php function f(Request $r) { $r->body(); }\nfunction g($rs) { array_map(function ($r) "
                 b"{ return $r->get(); }, $rs); }",
                 [("$r", "body", "Request"), ("$r", "get", None)], id="param-vs-closure"),
    pytest.param(b"<?php function f(Request $r) { $r->body(); }\nfunction g($rs) { array_map(fn($r) => $r->get(), $rs); }",
                 [("$r", "body", "Request"), ("$r", "get", None)], id="param-vs-arrow"),
    pytest.param(b"<?php function f(Request $r) { $r->body(); }\nfunction g($r) { $r->get(); }",
                 [("$r", "body", "Request"), ("$r", "get", None)], id="param-vs-untyped-param"),
    pytest.param(b"<?php function f() { $r = new Request(); $r->body(); }\nfunction g() { $r = make_router(); $r->get(); }",
                 [("$r", "body", "Request"), ("$r", "get", "=make_router()")], id="new-vs-call"),
])
def test_php(source: bytes, expected: list) -> None:
    assert _types(source, "php") == expected


# Further cases: forms the plan listed, plus C# top-level statements.
def _t(source: bytes, language: str, name: str) -> list[str | None]:
    return [f.receiver_type for f in parse_code(source, language).pending
            if f.relation == CALLS and f.is_member_call and f.to_name == name]


@pytest.mark.parametrize(("lang", "src", "call", "want"), [
    # Java
    pytest.param("java", b"class A { void f(Request r) { r.body(); } void g() { Router r = mk(); "
                 b"new Runnable() { public void run() { r.get(); } }; } }", "get", ["Router"], id="java-anon-sees-outer-local"),
    pytest.param("java", b"class B { Request r; } class C extends B { void g() { r.get(); } }", "get", ["Request"],
                 id="java-same-file-base-field"),
    pytest.param("java", b"enum E { X; private final Request r = null; void g() { r.get(); } }", "get", ["Request"],
                 id="java-enum-body-field"),
    pytest.param("java", b"record R(Request r) { void g() { r.get(); } }", "get", ["Request"], id="java-record-component"),
    pytest.param("java", b"class A { Request r; void g() { r.get(); Router r = mk(); r.go(); } }", "get", ["Request"],
                 id="java-local-after-call-reads-field"),
    pytest.param("java", b"class A { void g() { { Router r = mk(); } r.get(); } void f(Request r) { r.x(); } }", "get",
                 [None], id="java-block-local-out-of-scope"),
    pytest.param("java", b"class A { void g(Object o) { if (o instanceof Router r) { r.get(); } } void f(Request r) {} }",
                 "get", ["Router"], id="java-instanceof"),
    pytest.param("java", b"class A { void g() { try { x(); } catch (IOException | Oops e) { e.get(); } } void f(Request e) {} }",
                 "get", [None], id="java-multi-catch"),
    pytest.param("java", b"class A { void f(Request r) { r.body(); } void g() { var r = new Router(); r.get(); } }", "get",
                 ["Router"], id="java-var-new"),
    # C#
    pytest.param("csharp", b"class A { void F(Request r) {} void G() { Router r = Mk(); void L() { r.Get(); } } }", "Get",
                 ["Router"], id="cs-local-function-capture"),
    pytest.param("csharp", b"class A(Request r) { void G() { r.Get(); } }", "Get", ["Request"], id="cs-primary-ctor"),
    pytest.param("csharp", b"class A { Request R { get; } void F(Router R) {} void G() { R.Get(); } }", "Get", ["Request"],
                 id="cs-property"),
    pytest.param("csharp", b"Request p = Make();\np.Get();\n", "Get", ["Request"], id="cs-top-level-statements"),
    pytest.param("csharp", b"class A { void F(Request r) {} void G(List<Router> rs) { foreach (Router r in rs) { r.Get(); } } }",
                 "Get", ["Router"], id="cs-foreach-typed"),
    pytest.param("csharp", b"class A { void F(Request e) {} void G() { try { } catch (IOException e) { e.Get(); } } }", "Get",
                 ["IOException"], id="cs-catch"),
    # PHP
    pytest.param("php", b"<?php function f(Request $r) {}\nfunction g() { $r = new Router(); array_map(function () use ($r) "
                 b"{ $r->get(); }, []); }", "get", ["Router"], id="php-closure-use"),
    pytest.param("php", b"<?php function f(Request $r) {}\nfunction g() { $r = new Router(); array_map(function () "
                 b"{ $r->get(); }, []); }", "get", [None], id="php-closure-without-use"),
    pytest.param("php", b"<?php function g() { $r = new Router(); array_map(fn() => $r->get(), []); }", "get", ["Router"],
                 id="php-arrow-capture"),
    pytest.param("php", b"<?php function g() { $r = null; $r = new Router(); $r->get(); }", "get", ["Router"],
                 id="php-null-then-new"),
    pytest.param("php", b"<?php function g($c) { if ($c) { $r = new Router(); } else { $r = new Request(); } $r->get(); }",
                 "get", [None], id="php-two-new-types"),
    pytest.param("php", b"<?php function f(Request $r) {}\n$r = new Router();\n$r->get();\n", "get", ["Router"],
                 id="php-top-level"),
    pytest.param("php", b"<?php class A { private Request $r; function g() { $this->r->get(); } }", "get", ["Request"],
                 id="php-this-prop-unchanged"),
    pytest.param("php", b"<?php function f(Request $r) {}\nfunction g() { $r = make(); $r->get(); $r = new Router(); }", "get",
                 ["=make()"], id="php-later-binding-ignored"),
    # kill the plan review's mutants m03, m04, m05, m06, m08 and m10
    pytest.param("csharp", b"class A { void G(Request r) { Func<Router, int> f = (Router r) => r.Get(); } }", "Get", ["Router"],
                 id="cs-lambda-param-shadows-method-param"),
    pytest.param("java", b"class A { Request r; void g() { this.r.get(); } }", "get", ["Request"], id="java-this-field-unchanged"),
    pytest.param("java", b"class B { Request r; } class C { Router r; } class D { void g() { r.get(); } }", "get", [None],
                 id="java-unbound-fields-disagree"),
    pytest.param("java", b"class B { Request r; } class C { Router r; void g() { r.get(); } }", "get", ["Router"],
                 id="java-own-class-field-first"),
    pytest.param("java", b"class A { Request r; void g(Map<K, V> m) { m.forEach((r, v) -> r.get()); } }", "get", [None],
                 id="java-inferred-lambda-params-shadow-field"),
    pytest.param("csharp", b"class A { Request r; void G(List<Router> rs) { rs.ForEach(r => r.Get()); } }", "Get", [None],
                 id="cs-implicit-lambda-param-shadows-field"),
])
def test_scope_review(lang: str, src: bytes, call: str, want: list) -> None:
    assert _t(src, lang, call) == want


@pytest.mark.parametrize(("lang", "src", "call", "want"), [
    pytest.param("java", b"class A { Request r; void f(Router r) { this.r.get(); } }", "get", ["Request"],
                 id="java-this-field-not-param"),
    pytest.param("java", b"class A { void g() { var x = B.make().other(); x.get(); } }", "get", [None],
                 id="java-chain-result-untyped"),
    pytest.param("java", b"class A { void g(Router y) { var x = y.make(); x.get(); } }", "get", ["=Router.make()"],
                 id="java-typed-local-call"),
    pytest.param("java", b"class A { void g(List<R> ys) { ys.forEach(y -> { var x = y.make(); x.get(); }); } }", "get",
                 [None], id="java-untyped-head-call"),
    pytest.param("java", b"class A { void g() { var x = super.make(); x.get(); } }", "get", [None], id="java-super-call"),
    pytest.param("csharp", b"class A { async Task G() { var a = await this.LoadAsync(); a.Save(); } }", "Save",
                 ["=this.LoadAsync()#await"], id="cs-await"),
    pytest.param("csharp", b"class A { async Task G(Store s) { var a = await s.LoadAsync().ConfigureAwait(false); "
                 b"a.Save(); } }", "Save", ["=Store.LoadAsync()#await"], id="cs-await-configure"),
    pytest.param("csharp", b"class A { void G() { var a = Make<int>(); a.Save(); } }", "Save", ["=this.Make()"],
                 id="cs-generic-call"),
    pytest.param("csharp", b"class A { void G() { var a = base.Make(); a.Save(); } }", "Save", [None], id="cs-base-call"),
    pytest.param("csharp", b"class A { Registry r; void G() { r.TryUpdate<IsPolicy>(k); } }", "IsPolicy", [None],
                 id="cs-generic-method-call-keeps-todays-answer"),
    pytest.param("php", b"<?php function g(Request $y) { $x = $y; $x->get(); }", "get", ["Request"], id="php-copy"),
    pytest.param("php", b"<?php class A { function g() { $x = self::make(); $x->get(); $y = static::m(); $y->put(); } }",
                 "get", ["=this.make()"], id="php-self-call"),
    pytest.param("php", b"<?php function g() { $x = parent::make(); $x->get(); }", "get", [None], id="php-parent-call"),
    pytest.param("php", b"<?php function g() { array_map(function (Stats $t) use (&$s) { $s = $t; }, []); $s->get(); }",
                 "get", ["Stats"], id="php-by-ref-closure-write"),
    pytest.param("php", b"<?php function g() { array_map(function (Stats $t) use ($s) { $s = $t; }, []); $s->get(); }",
                 "get", [None], id="php-by-value-closure-write"),
    pytest.param("php", b"<?php function g($c) { $x = $c ? new A() : f(); $x->get(); }", "get", [None],
                 id="php-other-value"),
    pytest.param("php", b"<?php class A { private Jar $jar; function g() { $x = $this->jar->find(); $x->get(); } }",
                 "get", ["=Jar.find()"], id="php-this-property-call"),
    pytest.param("php", b"<?php class A { function __construct(private Jar $jar) {} function g() { $x = $this->jar->find(); "
                 b"$x->get(); } }", "get", ["=Jar.find()"], id="php-promoted-property-call"),
    pytest.param("java", b"class A { Jar jar; void g(Router jar) { var x = this.jar.find(); x.get(); } }", "get",
                 ["=Jar.find()"], id="java-this-field-call"),
    pytest.param("csharp", b"class A { Jar jar; void G(Router jar) { var x = this.jar.Find(); x.Get(); } }", "Get",
                 ["=Jar.Find()"], id="cs-this-field-call"),
])
def test_call_typing(lang: str, src: bytes, call: str, want: list) -> None:
    assert _t(src, lang, call) == want


@pytest.mark.parametrize(("lang", "src", "want"), [
    pytest.param("java", b"class B<T> { T get() {} <K> K any() {} Foo<T> box() {} Foo m(int x) {} Bar m() {} void v() {} }",
                 {"B.box()": "Foo", "B.m()": "?"}, id="java"),
    pytest.param("csharp", b"class B<T> { T Get() {} K Any<K>() {} Task<Foo> LoadAsync() {} Foo M(int x) {} Bar M() {} "
                 b"IList<T> All() {} }",
                 {"B.LoadAsync()": "Task`1", "B.LoadAsync()#await": "Foo", "B.All()": "IList`1", "B.M()": "?"},
                 id="csharp"),
    pytest.param("php", b"<?php class B { function me(): static {} function s(): ?self {} function r(): ?\\App\\Req {} "
                 b"function n(): int {} function u() {} }\nfunction make(): Router {}",
                 {"B.me()": "static", "B.s()": "B", "B.r()": "Req", "make()": "Router"}, id="php"),
])
def test_declared_returns_in_the_type_table(lang: str, src: bytes, want: dict) -> None:
    table = parse_code(src, lang).type_table
    assert {k: v for k, v in table.items() if k.endswith((")", "#await"))} == want


def test_java_table_drops_a_name_written_with_two_types() -> None:
    table = parse_code(b"class A { void f(Request r) {} void g(Router r) {} void h(Request q) {} }", "java").type_table
    assert "r" not in table and table["q"] == "Request"


# Implementation review: a same-named field makes a missing binding show up as a wrong type (each kills a mutant).
@pytest.mark.parametrize(("lang", "src", "call", "want"), [
    pytest.param("java", b"class A { Request r; void g(List<Router> rs) { rs.forEach(r -> r.get()); } }", "get", [None],
                 id="java-single-lambda-param-shadows-field"),
    pytest.param("java", b"class A { Request res; void g() { try (var res = new Res()) { res.use(); } } }", "use",
                 ["Res"], id="java-try-resource-shadows-field"),
    pytest.param("java", b"class A { Request w; void g(Object o) { switch (o) { case Router w -> w.go(); "
                 b"default -> {} } } }", "go", ["Router"], id="java-switch-pattern-shadows-field"),
    pytest.param("java", b"class Outer { Request x; class Inner extends Base { void m() { this.x.go(); } } }", "go",
                 [None], id="java-this-x-is-the-inner-class-only"),
    pytest.param("csharp", b"class Outer { Request x; class Inner : Base { void M() { this.x.Go(); } } }", "Go",
                 [None], id="cs-this-x-is-the-inner-class-only"),
    pytest.param("csharp", b"class A { Request x; void G(List<Router> xs) { var q = from x in xs select x.Go(); } }",
                 "Go", [None], id="cs-query-variable-shadows-field"),
    pytest.param("php", b"<?php function g($rs) { $r = new A(); foreach ($rs as $r) { $r->get(); } }", "get", [None],
                 id="php-foreach-rebinding-disagrees"),
])
def test_scope_shadows_a_same_named_field(lang: str, src: bytes, call: str, want: list) -> None:
    assert _t(src, lang, call) == want


# CodeRabbit round 1: each case typed the receiver wrongly before its fix.
@pytest.mark.parametrize(("lang", "src", "call", "want"), [
    pytest.param("java", b"class A { Request r; void g() { try (var r = new Res()) { r.use(); } catch (Exception e) "
                 b"{ r.get(); } } }", "get", ["Request"], id="java-try-resource-not-in-catch"),
    pytest.param("java", b"class Outer { Request mk() { return null; } void g() { var x = mk(); class Inner { "
                 b"Router mk() { return null; } void h() { x.go(); } } } }", "go", [None],
                 id="java-captured-this-call-untyped"),
    pytest.param("csharp", b"class A { Request r; void F(Router r) { r.A(); } void G() { var (r, (s, t)) = Pair(); "
                 b"r.Get(); t.Get(); } }", "Get", [None, None], id="cs-deconstruction-shadows-field"),
    pytest.param("csharp", b"class A { Request r; void G(object o) { if (o is Router {} r) { r.Get(); } } }", "Get",
                 ["Router"], id="cs-recursive-pattern"),
    pytest.param("csharp", b"class A { Request Make() => null; void G() { Router Make() => null; var x = Make(); "
                 b"x.Get(); } }", "Get", [None], id="cs-local-function-not-the-method"),
    pytest.param("php", b"<?php function g() { $r = make(); [[$r]] = o(); $r->get(); }", "get", [None],
                 id="php-nested-destructuring-write"),
    pytest.param("php", b"<?php function g() { $r = make(); ['a' => [$r]] = o(); $r->get(); }", "get", [None],
                 id="php-keyed-nested-destructuring-write"),
    pytest.param("php", b"<?php function g(Request $r) { $r = $r->with(); }", "with", ["Request"],
                 id="php-assignment-rhs-reads-the-earlier-binding"),
    pytest.param("php", b"<?php function g() { $r = make(); $o = new Router(); $r =& $o; $r->get(); }", "get", [None],
                 id="php-reference-assignment-write"),
    pytest.param("php", b"<?php namespace App; function g() { $r = \\Other\\make(); $r->get(); }", "get", [None],
                 id="php-qualified-function-untyped"),
    pytest.param("php", b"<?php class C { private Outer $a; private Store $b; function g() { "
                 b"$x = $this->a->b->make(); $x->go(); } }", "go", [None], id="php-this-property-chain-untyped"),
])
def test_coderabbit_round_1(lang: str, src: bytes, call: str, want: list) -> None:
    assert _t(src, lang, call) == want


# CodeRabbit round 2: each case typed the receiver wrongly before its fix.
@pytest.mark.parametrize(("lang", "src", "call", "want"), [
    pytest.param("java", b"class A { Request r; void g() { for (Router r : r.all()) { r.get(); } } }", "all",
                 ["Request"], id="java-enhanced-for-collection-reads-the-field"),
    pytest.param("java", b"class A { Request r; void g() { for (Router r : r.all()) { r.get(); } } }", "get",
                 ["Router"], id="java-enhanced-for-body-reads-the-loop-variable"),
    pytest.param("csharp", b"class A { Request r; void G() { foreach (Router r in r.All()) { r.Get(); } } }", "All",
                 ["Request"], id="cs-foreach-collection-reads-the-field"),
    pytest.param("csharp", b"class A { Request r; void G() { foreach (Router r in r.All()) { r.Get(); } } }", "Get",
                 ["Router"], id="cs-foreach-body-reads-the-loop-variable"),
    pytest.param("csharp", b"class A { Request r; void G() { foreach (var (r, (s, t)) in Pairs()) { r.Get(); "
                 b"t.Get(); } } }", "Get", [None, None], id="cs-foreach-tuple-shadows-field"),
    pytest.param("csharp", b"class A { Request value; Router P { set { value.Get(); } } }", "Get", ["Router"],
                 id="cs-setter-value-is-the-property-type"),
    pytest.param("php", b"<?php function g($pairs) { $r = make(); foreach ($pairs as [$r]) { $r->get(); } }", "get",
                 [None], id="php-foreach-destructuring-write"),
    pytest.param("php", b"<?php function g($pairs) { $r = make(); foreach ($pairs as $k => ['a' => [$r]]) "
                 b"{ $r->get(); } }", "get", [None], id="php-foreach-keyed-nested-destructuring-write"),
    pytest.param("php", b"<?php function g() { $r = new Request(); $f = function ($c) use ($r) { "
                 b"if ($c) $r = new Router(); $r->go(); }; }", "go", [None], id="php-closure-keeps-the-captured-value"),
    pytest.param("php", b"<?php function g() { $r = new Request(); $f = function () use ($r) { $r->go(); }; "
                 b"$r = new Router(); }", "go", ["Request"], id="php-value-capture-is-a-snapshot"),
    pytest.param("php", b"<?php function g() { $r = make(); $f = function () use (&$r) { $r->go(); }; "
                 b"$r = new Router(); $f(); }", "go", [None], id="php-reference-capture-sees-later-writes"),
    pytest.param("php", b"<?php function g() { $r = new Router(); $f = function () use (&$r) { $r->go(); }; }",
                 "go", ["Router"], id="php-reference-capture-one-write"),
])
def test_coderabbit_round_2(lang: str, src: bytes, call: str, want: list) -> None:
    assert _t(src, lang, call) == want


@pytest.mark.parametrize(("lang", "src", "want"), [
    pytest.param("java", b"class B { Foo[] all() {} Foo one() {} Bar m() {} Bar[] m(int x) {} }",
                 {"B.one()": "Foo", "B.m()": "?"}, id="java"),
    pytest.param("csharp", b"class B { Foo[] All() {} Task<Foo[]> LoadAsync() {} Bar M() {} Bar[] M(int x) {} }",
                 {"B.LoadAsync()": "Task`1", "B.M()": "?"}, id="csharp"),
])
def test_an_array_return_is_not_its_element_type(lang: str, src: bytes, want: dict) -> None:
    table = parse_code(src, lang).type_table
    assert {k: v for k, v in table.items() if k.endswith((")", "#await"))} == want


def test_php_reassigned_chain_is_linear() -> None:
    """`$q = $q->where(..)` repeated: each binding is typed once, not once per later read (it was exponential)."""
    src = b"<?php function f(Query $q) {\n" + b"    $q = $q->where('a', 1);\n    $q->get();\n" * 300 + b"}\n"
    calls = [f for f in parse_code(src, "php").pending if f.relation == CALLS and f.to_name == "where"]
    assert len(calls) == 300 and calls[0].receiver_type == "Query"


# CodeRabbit round 3: each case typed the receiver wrongly before its fix.
@pytest.mark.parametrize(("lang", "src", "call", "want"), [
    pytest.param("csharp", b"class A { Request r; void G() { var q = from r in r.All() select r.Get(); } }", "All",
                 ["Request"], id="cs-query-collection-reads-the-field"),
    pytest.param("csharp", b"class A { Request r; void G() { var q = from r in r.All() select r.Get(); } }", "Get",
                 [None], id="cs-query-body-reads-the-query-variable"),
    pytest.param("csharp", b"class B { protected Request r; } class A(Router r) : B { void G() { this.r.Go(); "
                 b"r.Get(); } }", "Go", [None], id="cs-this-x-is-not-a-primary-constructor-parameter"),
    pytest.param("csharp", b"class B { protected Request r; } class A(Router r) : B { void G() { this.r.Go(); "
                 b"r.Get(); } }", "Get", ["Router"], id="cs-bare-name-reads-the-primary-constructor-parameter"),
    pytest.param("csharp", b"record A(Router R) { void G() { this.R.Go(); } }", "Go", ["Router"],
                 id="cs-record-positional-parameter-is-a-property"),
    pytest.param("php", b"<?php function g(Request $r) { foreach ($r->all() as $r) { $r->get(); } }", "all",
                 ["Request"], id="php-foreach-collection-reads-the-earlier-binding"),
    pytest.param("php", b"<?php function g(Request $r) { foreach ($r->all() as $k => [$r]) { $r->get(); } }", "get",
                 [None], id="php-foreach-body-reads-the-loop-variable"),
])
def test_coderabbit_round_3(lang: str, src: bytes, call: str, want: list) -> None:
    assert _t(src, lang, call) == want


def test_java_anonymous_class_return_is_not_the_enclosing_class() -> None:
    src = b"class A { Request make() { return null; } void g() { new Object() { Router make() { return null; } }; } }"
    assert parse_code(src, "java").type_table["A.make()"] == "Request"


# CodeRabbit round 4: a by-reference closure's foreach or catch write reaches the outer variable.
@pytest.mark.parametrize(("src", "want"), [
    pytest.param(b"<?php function g() { $r = make(); $f = function () use (&$r) { foreach ([new Router()] as $r) {} }; "
                 b"$f(); $r->go(); }", [None], id="php-by-ref-closure-foreach-write"),
    pytest.param(b"<?php function g() { $r = make(); $f = function () use (&$r) { try {} catch (Oops $r) {} }; "
                 b"$f(); $r->go(); }", [None], id="php-by-ref-closure-catch-write"),
    pytest.param(b"<?php function g() { $r = new Router(); $f = function () use (&$s) { foreach ($x as $r) {} }; "
                 b"$r->go(); }", ["Router"], id="php-by-ref-closure-other-name-untouched"),
])
def test_coderabbit_round_4(src: bytes, want: list) -> None:
    assert _t(src, "php", "go") == want
