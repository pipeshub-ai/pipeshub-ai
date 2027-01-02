"""A Java, C# or PHP method call never links to the type of another method's same-named parameter, neither
through the parser's file-wide table nor through the builder's bare-name fallback (`file_wide_receiver_types`)."""
import pytest

from app.config.constants.arangodb import RecordRelations

from .test_import_binding import _build, _targets

CALLS = RecordRelations.CALLS.value

CASES = {
    "java": ({
        "app/Request.java": b"package app;\npublic class Request { public void body() {} public void get() {} }\n",
        "app/Router.java": b"package app;\npublic class Router { public static Router make() { return null; } "
                           b"public void get() {} }\n",
        "app/Ctl.java": b"package app;\nclass Ctl { void f(Request r) { r.body(); } "
                        b"void g() { var r = Router.make(); r.get(); } }\n",
    }, "app/Ctl.java", "app/Request.java::method:Request.get", "app/Request.java::method:Request.body"),
    "csharp": ({
        "App/Request.cs": b"namespace App { public class Request { public void Body() {} public void Get() {} } }\n",
        "App/Router.cs": b"namespace App { public class Router { public static Router Make() => null; "
                         b"public void Get() {} } }\n",
        "App/Ctl.cs": b"namespace App { class Ctl { void F(Request r) { r.Body(); } "
                      b"void G() { var r = Router.Make(); r.Get(); } } }\n",
    }, "App/Ctl.cs", "App/Request.cs::method:App.Request.Get", "App/Request.cs::method:App.Request.Body"),
    "php": ({
        "src/Request.php": b"<?php\nnamespace App;\nclass Request { function body() {} function get() {} }\n",
        "src/Ctl.php": b"<?php\nnamespace App;\nclass Ctl { function f(Request $r) { $r->body(); } "
                       b"function g() { $r = make_router(); $r->get(); } }\n",
    }, "src/Ctl.php", "src/Request.php::method:App.Request.get", "src/Request.php::method:App.Request.body"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("language", list(CASES))
async def test_another_methods_parameter_never_types_a_local(graph, index_file, language) -> None:
    files, caller, wrong, right = CASES[language]
    for i, (path, src) in enumerate(files.items()):
        await index_file(f"r{i}", path, src, language)
    await _build(graph)
    targets = _targets(graph, CALLS, caller)
    assert right in targets   # the parameter still types its own method's call
    assert wrong not in targets


async def _calls_from(graph, index_file, language: str, files: dict[str, bytes], caller: str) -> set[str]:
    for i, (path, src) in enumerate(files.items()):
        await index_file(f"r{i}", path, src, language)
    await _build(graph)
    return _targets(graph, CALLS, caller)


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["java", "csharp"])
async def test_a_call_result_is_typed_by_the_callees_declared_return(graph, index_file, language) -> None:
    """`var r = Router.make()` with `static Router make()` in another file: `r.get()` is Router's."""
    files, caller, _, _ = CASES[language]
    wanted = {"java": "app/Router.java::method:Router.get", "csharp": "App/Router.cs::method:App.Router.Get"}
    assert wanted[language] in await _calls_from(graph, index_file, language, files, caller)


@pytest.mark.asyncio
async def test_php_call_results_and_copies(graph, index_file) -> None:
    files = {
        "src/Router.php": b"<?php\nnamespace App;\nclass Router { static function make(): Router { return new Router(); }"
                          b" function me(): static { return $this; } function get() {} function put() {} }\n",
        "src/Ctl.php": b"<?php\nnamespace App;\nclass Ctl { function f(Request $r) {} function g() { $r = Router::make(); "
                       b"$q = $r; $q->get(); } function h(Router $t) { $s = $t->me(); $s->put(); } }\n",
    }
    targets = await _calls_from(graph, index_file, "php", files, "src/Ctl.php")
    assert {"src/Router.php::method:App.Router.get", "src/Router.php::method:App.Router.put"} <= targets


@pytest.mark.asyncio
async def test_csharp_awaited_task_result(graph, index_file) -> None:
    files = {
        "App/Store.cs": b"namespace App { public class Item { public void Save() {} } public class Store { "
                        b"public async Task<Item> LoadAsync() => null; } }\n",
        "App/Ctl.cs": b"namespace App { class Ctl { Store s; async Task G() { var i = await s.LoadAsync(); i.Save(); } } }\n",
    }
    assert "App/Store.cs::method:App.Item.Save" in await _calls_from(graph, index_file, "csharp", files, "App/Ctl.cs")


@pytest.mark.asyncio
async def test_an_untyped_call_result_takes_no_file_table_guess(graph, index_file) -> None:
    """`var r = lib.make()` the builder cannot type: no fallback to the file's `Request r` of another method."""
    files = {
        "app/Request.java": b"package app;\npublic class Request { public void get() {} }\n",
        "app/Ctl.java": b"package app;\nclass Ctl { Request r; void g() { var r = mk(); r.get(); } Object mk() "
                        b"{ return null; } }\n",
    }
    # The file's table says `r` is Request (the field); g's `r` is mk()'s Object.
    assert "app/Request.java::method:Request.get" not in await _calls_from(graph, index_file, "java", files, "app/Ctl.java")


@pytest.mark.asyncio
async def test_kotlin_still_typed_by_its_own_table(graph, index_file) -> None:
    """The jvm family's builder fallback is off: a Kotlin call is typed by the Kotlin parser's scoped table."""
    files = {
        "app/Request.kt": b"package app\nclass Request { fun body() {} }\n",
        "app/Ctl.kt": b"package app\nclass Ctl { fun f(r: Request) { r.body() } }\n",
    }
    assert "app/Request.kt::method:Request.body" in await _calls_from(graph, index_file, "kotlin", files, "app/Ctl.kt")


UNTYPED = {
    "java": ("app/Ctl.java", b"package app;\nclass Ctl { void f(Request r) { r.body(); } "
                             b"void g(java.util.List<Object> rs) { rs.forEach(r -> r.get()); } }\n"),
    "csharp": ("App/Ctl.cs", b"namespace App { class Ctl { void F(Request r) { r.Body(); } "
                             b"void G(System.Collections.Generic.List<object> rs) { rs.ForEach(r => r.Get()); } } }\n"),
    "php": ("src/Ctl.php", b"<?php\nnamespace App;\nclass Ctl { function f(Request $r) { $r->body(); } "
                           b"function g($r) { $r->get(); } }\n"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("language", list(UNTYPED))
async def test_an_untyped_binding_takes_no_file_table_guess(graph, index_file, language) -> None:
    """A lambda or untyped parameter the parser leaves untyped: the builder's bare-name fallback is off."""
    files, _, wrong, right = CASES[language]
    caller, source = UNTYPED[language]
    request = next(path for path in files if "Request" in path)
    targets = await _calls_from(graph, index_file, language, {request: files[request], caller: source}, caller)
    assert right in targets and wrong not in targets


@pytest.mark.asyncio
async def test_an_ambiguous_declared_return_links_nothing(graph, index_file) -> None:
    """`Item make()` where two packages define Item and the callee's file imports neither: no guess."""
    files = {
        "x/Item.java": b"package x;\npublic class Item { public void get() {} }\n",
        "y/Item.java": b"package y;\npublic class Item { public void get() {} }\n",
        "app/Ctl.java": b"package app;\nclass Ctl { Item make() { return null; } void g() { var i = make(); i.get(); } }\n",
    }
    targets = await _calls_from(graph, index_file, "java", files, "app/Ctl.java")
    assert not {"x/Item.java::method:Item.get", "y/Item.java::method:Item.get"} & targets


@pytest.mark.asyncio
async def test_this_call_result_typed(graph, index_file) -> None:
    """`var r = mk()` with `Router mk()` in the same class: `r.get()` is Router's (the common `=this.F()` form)."""
    files = {
        "app/Router.java": b"package app;\npublic class Router { public void get() {} }\n",
        "app/Ctl.java": b"package app;\nclass Ctl { Router mk() { return null; } void g() { var r = mk(); r.get(); } }\n",
    }
    assert "app/Router.java::method:Router.get" in await _calls_from(graph, index_file, "java", files, "app/Ctl.java")


@pytest.mark.asyncio
async def test_an_ambiguous_static_owner_links_nothing(graph, index_file) -> None:
    """`Maker.make()` where two packages define Maker (different returns) and Ctl imports neither: no guess."""
    files = {
        "x/Maker.java": b"package x;\npublic class Maker { public static A make() { return null; } }\n",
        "x/A.java": b"package x;\npublic class A { public void get() {} }\n",
        "y/Maker.java": b"package y;\npublic class Maker { public static B make() { return null; } }\n",
        "y/B.java": b"package y;\npublic class B { public void get() {} }\n",
        "app/Ctl.java": b"package app;\nclass Ctl { void g() { var i = Maker.make(); i.get(); } }\n",
    }
    targets = await _calls_from(graph, index_file, "java", files, "app/Ctl.java")
    assert not {"x/A.java::method:A.get", "y/B.java::method:B.get"} & targets


@pytest.mark.asyncio
async def test_php_bare_call_result_never_typed_by_a_same_file_method(graph, index_file) -> None:
    """`$q = helper()` calls a function `helper`, never the method `Other::helper` (PHP's bare-call rule)."""
    files = {
        "src/Router.php": b"<?php\nnamespace App;\nclass Router { function go() {} }\n",
        "src/Other.php": b"<?php\nnamespace App;\nclass Other { function helper(): Router { return new Router(); } "
                         b"function m() { $q = helper(); $q->go(); } }\n",
    }
    assert "src/Router.php::method:App.Router.go" not in await _calls_from(
        graph, index_file, "php", files, "src/Other.php")


@pytest.mark.asyncio
async def test_php_bare_call_result_typed_when_a_method_shares_the_functions_name(graph, index_file) -> None:
    """A function `make()` and a method `Router::make()` in one file: `$m = make()` is the function's Request."""
    files = {
        "src/a.php": b"<?php\nnamespace App;\nclass Request { function go() {} }\n"
                     b"class Router { static function make(): Router { return new Router(); } }\n"
                     b"function make(): Request { return new Request(); }\n"
                     b"class Ctl { function bare() { $m = make(); $m->go(); } }\n",
    }
    assert "src/a.php::method:App.Request.go" in await _calls_from(graph, index_file, "php", files, "src/a.php")


@pytest.mark.asyncio
async def test_java_inherited_overload_with_another_return_links_nothing(graph, index_file) -> None:
    """`get(1)` is Base's `Router get(int)`; Derived's `Request get(String)` is another overload the builder cannot
    tell apart without parameter types: no edge rather than Request's."""
    files = {
        "o/Router.java": b"package o;\nclass Router { void go() {} }\n",
        "o/Request.java": b"package o;\nclass Request { void go() {} }\n",
        "o/Base.java": b"package o;\nclass Base { Router get(int i) { return null; } }\n",
        "o/Derived.java": b"package o;\nclass Derived extends Base { Request get(String s) { return null; } "
                          b"void m() { var x = get(1); x.go(); } }\n",
    }
    targets = await _calls_from(graph, index_file, "java", files, "o/Derived.java")
    assert not {"o/Request.java::method:Request.go", "o/Router.java::method:Router.go"} & targets


@pytest.mark.asyncio
async def test_java_inherited_overloads_that_disagree_link_nothing(graph, index_file) -> None:
    """Base's own overloads `Router get(int)` / `Other get(double)` disagree, so Base records no one return; that
    still blocks Derived's `Request get(String)` for `get(1)`."""
    files = {
        "o/Router.java": b"package o;\nclass Router { void go() {} }\n",
        "o/Request.java": b"package o;\nclass Request { void go() {} }\n",
        "o/Other.java": b"package o;\nclass Other { void go() {} }\n",
        "o/Base.java": b"package o;\nclass Base { Router get(int i) { return null; } Other get(double d) { return null; } }\n",
        "o/Derived.java": b"package o;\nclass Derived extends Base { Request get(String s) { return null; } "
                          b"void m() { var x = get(1); x.go(); } }\n",
    }
    targets = await _calls_from(graph, index_file, "java", files, "o/Derived.java")
    assert not {"o/Request.java::method:Request.go", "o/Router.java::method:Router.go",
                "o/Other.java::method:Other.go"} & targets


@pytest.mark.asyncio
async def test_java_covariant_override_still_typed(graph, index_file) -> None:
    """Base `Animal make()`, Derived `Dog make()` (Dog extends Animal): both reach `Animal.eat`, so it links."""
    files = {
        "o/Animal.java": b"package o;\nclass Animal { void eat() {} }\n",
        "o/Dog.java": b"package o;\nclass Dog extends Animal {}\n",
        "o/Base.java": b"package o;\nclass Base { Animal make() { return null; } }\n",
        "o/Derived.java": b"package o;\nclass Derived extends Base { Dog make() { return null; } "
                          b"void m() { var x = make(); x.eat(); } }\n",
    }
    assert "o/Animal.java::method:Animal.eat" in await _calls_from(graph, index_file, "java", files, "o/Derived.java")


@pytest.mark.asyncio
async def test_csharp_partial_overload_with_another_return_links_nothing(graph, index_file) -> None:
    """`p.Get(1)` with `Request Get()` in one part of `partial class P` and `Router Get(int)` in another: no edge."""
    files = {
        "N/Types.cs": b"namespace N { public class Router { public void Go() {} } "
                      b"public class Request { public void Go() {} } }\n",
        "N/A.cs": b"namespace N { public partial class P { public Request Get() => null; } "
                  b"class C { void M(P p) { var g = p.Get(1); g.Go(); } } }\n",
        "N/B.cs": b"namespace N { public partial class P { public Router Get(int x) => null; } }\n",
    }
    targets = await _calls_from(graph, index_file, "csharp", files, "N/A.cs")
    assert not {"N/Types.cs::method:N.Request.Go", "N/Types.cs::method:N.Router.Go"} & targets


@pytest.mark.asyncio
async def test_php_static_return_is_the_called_class(graph, index_file) -> None:
    """`Base::make(): static` called as `Child::make()`: the result is a Child, so `go` is Child's, not Base's."""
    files = {
        "src/Base.php": b"<?php\nnamespace App;\nclass Base { static function make(): static { return new static(); }"
                        b" function go() {} }\n",
        "src/Child.php": b"<?php\nnamespace App;\nclass Child extends Base { function go() {} }\n",
        "src/Ctl.php": b"<?php\nnamespace App;\nclass Ctl { function g() { $r = Child::make(); $r->go(); } }\n",
    }
    targets = await _calls_from(graph, index_file, "php", files, "src/Ctl.php")
    assert "src/Child.php::method:App.Child.go" in targets and "src/Base.php::method:App.Base.go" not in targets
