"""A bare call to a parameter or local is no CALLS fact, and what the shadow guard
must leave alone: a name the function binds by import, `global` or `nonlocal`, a comprehension's own
variable, a class-body name seen from that class's methods, and a nested function declaration all
still resolve. The guard runs for the families with the scope-names collector (Python, JS/TS).
"""
import pytest

from app.config.constants.arangodb import RecordRelations

from .test_import_binding import _build

CALLS = RecordRelations.CALLS.value


pytestmark = pytest.mark.asyncio


HELPERS = b'''
def g():
    return 1


def unused(task):
    return task
'''

PY = b'''
def local_import():
    from app.helpers import g
    return g()


def declared_global():
    global g
    return g()


def comprehension(xs):
    ys = [g for g in xs]
    return g(), ys


class Holder:
    g = 1
    h = g()

    def method(self):
        return g()


def factory():
    class Local:
        g = 1

        def method(self):
            return g()

    return Local


def parameter(g):
    return g()
'''

PY_WITH_MODULE_G = b'''
from app.helpers import g
''' + PY


async def _py(graph, index_file) -> set[str]:
    await index_file("recH", "app/helpers.py", HELPERS, "python")
    await index_file("recU", "app/use.py", PY_WITH_MODULE_G, "python")
    await _build(graph)
    return {(e["_from"].partition("/")[2], e["_to"].partition("/")[2]) for e in graph.code_edges(CALLS)}


def _callers_of(graph, edges: set, target: str) -> set[str]:
    return {graph.blocks[src]["qualifiedName"] for src, dst in edges
            if src in graph.blocks and graph.blocks.get(dst, {}).get("qualifiedName") == target}


async def test_names_bound_by_import_global_nonlocal_comprehension_or_class_body_still_resolve(
        graph, index_file) -> None:
    callers = _callers_of(graph, await _py(graph, index_file), "function:g")
    assert {"function:local_import", "function:declared_global", "function:comprehension",
            "method:Holder.method", "method:factory.Local.method"} <= callers, callers
    assert "function:parameter" not in callers  # the parameter `g` is called, never the module's g


async def test_a_class_body_name_shadows_the_body_itself(graph, index_file) -> None:
    callers = _callers_of(graph, await _py(graph, index_file), "function:g")
    assert not {c for c in callers if c.startswith("field:")}, callers  # `h = g()` calls Holder's own `g`


SAME_NAMED_METHOD = b'''
def simplify(expr, **kwargs):
    return expr


class Expr:
    def simplify(self, **kwargs):
        return simplify(self, **kwargs)

    def other(self):
        return simplify(self)
'''


async def test_a_bare_call_in_a_method_is_the_module_function_not_a_same_named_method(graph, index_file) -> None:
    # sympy: `Expr.simplify` returns `simplify(self, ...)`; the bare name skips the class body, so it is the module
    # function, never the method itself (no edge at all: the method and the function were two same-file candidates).
    await index_file("recS", "app/simplify.py", SAME_NAMED_METHOD, "python")
    await _build(graph)
    edges = {(e["_from"].partition("/")[2], e["_to"].partition("/")[2]) for e in graph.code_edges(CALLS)}
    assert _callers_of(graph, edges, "function:simplify") == {"method:Expr.simplify", "method:Expr.other"}
    assert not _callers_of(graph, edges, "method:Expr.simplify")


CLASS_BODY = b'''
def deco(f):
    return f


class K:
    def deco(f):
        return f

    @deco
    def m(self):
        return 1

    helper = deco(m)

    def _g(self):
        return 1

    def _s(self, value):
        pass

    x = property(_g, _s)
    table = {"m": m}

    def later(self):
        return deco(self)
'''


async def test_class_body_code_reaches_the_class_own_earlier_definitions(graph, index_file) -> None:
    # A class body runs in the class namespace, top-down: decorators, field values and tables see its methods,
    # while a method body (`later`) does not.
    await index_file("recK", "app/k.py", CLASS_BODY, "python")
    await _build(graph)

    def edges(relation: str) -> set[tuple[str, str]]:
        return {tuple(graph.blocks[e[k].split("/", 1)[1]]["qualifiedName"] for k in ("_from", "_to"))
                for e in graph.code_edges(relation)}
    assert edges(CALLS) == {("method:K.m", "method:K.deco"), ("field:K.helper", "method:K.deco"),
                            ("method:K.later", "function:deco")}
    assert edges(RecordRelations.INDIRECT_CALL.value) == {
        ("field:K.helper", "method:K.m"), ("field:K.x", "method:K._g"), ("field:K.x", "method:K._s"),
        ("field:K.table", "method:K.m")}


TS = b'''
import { helper } from "./helpers";

export function run(): number {
  function g(): number {
    return 1;
  }
  submit(g);
  return g() + helper();
}

export function shadowed(g: () => number): number {
  return g();
}
'''


TS_HELPERS = b"export function helper(): number {\n  return 1;\n}\n\nexport function g(): number {\n  return 2;\n}\n"


async def test_typescript_shares_the_guard_a_nested_function_resolves_and_a_parameter_shadows(
        graph, index_file) -> None:
    """The scope collector is shared with JS/TS: `run`'s `g()` is its nested `function g`, and
    `shadowed(g)`'s `g()` calls the parameter, never helpers.ts's exported `g`."""
    await index_file("recTH", "app/helpers.ts", TS_HELPERS, "typescript")
    await index_file("recTU", "app/use.ts", TS, "typescript")
    await _build(graph)
    edges = {(graph.blocks.get(e["_from"].partition("/")[2], {}).get("qualifiedName"),
              graph.blocks.get(e["_to"].partition("/")[2], {}).get("qualifiedName")) for e in graph.code_edges(CALLS)}
    assert edges == {("function:run", "function:run.g"), ("function:run", "function:helper")}


NESTED_DECORATOR = b'''
def wrap(f):
    return f


def make_decorator():
    return wrap


class K:
    def make_decorator():
        return wrap

    @wrap(make_decorator())
    def m(self):
        return 1

    @wrap(lambda f: make_decorator())
    def n(self):
        return 1
'''


async def test_a_call_nested_in_a_decorator_reads_the_class_body(graph, index_file) -> None:
    # `make_decorator()` inside `@wrap(...)` runs in the class namespace, as the decorator itself does; a lambda's
    # body runs later, in its own scope, which skips the class body.
    await index_file("recN", "app/n.py", NESTED_DECORATOR, "python")
    await _build(graph)
    edges = {(e["_from"].partition("/")[2], e["_to"].partition("/")[2]) for e in graph.code_edges(CALLS)}
    assert _callers_of(graph, edges, "method:K.make_decorator") == {"method:K.m"}
    assert _callers_of(graph, edges, "function:make_decorator") == {"method:K.n"}


BUILTIN_OUTER = b'''
def make_decorator():
    return None


def f():
    return 1


class K:
    def make_decorator():
        return None

    @getattr(make_decorator(), "wrap")
    def m(self):
        return 1

    def f():
        return 1

    value = f()

    def f():
        return 2
'''


async def test_a_decorator_under_a_builtin_and_a_redefined_class_name(graph, index_file) -> None:
    # `getattr` is a builtin with no fact of its own, so the nested call is the first; `value = f()` runs the first
    # `f`, which the second rebinds after it.
    await index_file("recG", "app/g.py", BUILTIN_OUTER, "python")
    await _build(graph)
    edges = {(e["_from"].partition("/")[2], e["_to"].partition("/")[2]) for e in graph.code_edges(CALLS)}
    assert _callers_of(graph, edges, "method:K.make_decorator") == {"method:K.m"}
    assert _callers_of(graph, edges, "method:K.f#2") == {"field:K.value"}
    assert not _callers_of(graph, edges, "function:make_decorator") | _callers_of(graph, edges, "function:f")


PROPERTY_ALIAS = b'''
class F:
    @property
    def left_expr(self):
        return 1

    @left_expr.setter
    def left_expr(self, value):
        pass

    left = left_expr
'''


async def test_a_class_body_alias_of_a_property_is_its_getter(graph, index_file) -> None:
    # sqlalchemy `FunctionAsBinary`: `left = left_expr` after the setter names the property, whose getter is the
    # `@property` definition, not the setter written last.
    await index_file("recF", "app/f.py", PROPERTY_ALIAS, "python")
    await _build(graph)
    assert {(graph.blocks[e["_from"].split("/", 1)[1]]["qualifiedName"],
             graph.blocks[e["_to"].split("/", 1)[1]]["qualifiedName"])
            for e in graph.code_edges(RecordRelations.INDIRECT_CALL.value)} == {("field:F.left", "method:F.left_expr")}


NESTED_FIELD_SCOPES = b'''
def f():
    return 0


class C:
    def f():
        return 1

    callback = lambda: f()
    values = [f() for _ in range(1)]
    firsts = [x for x in f()]
'''


async def test_a_lambda_or_comprehension_in_a_class_field_skips_the_class_body(graph, index_file) -> None:
    # A lambda's or comprehension's body has its own scope, which skips the class body; a comprehension's first
    # iterable is evaluated in the class body.
    await index_file("recC", "app/c.py", NESTED_FIELD_SCOPES, "python")
    await _build(graph)
    edges = {(e["_from"].partition("/")[2], e["_to"].partition("/")[2]) for e in graph.code_edges(CALLS)}
    assert _callers_of(graph, edges, "method:C.f") == {"field:C.firsts"}
    assert _callers_of(graph, edges, "function:f") == {"field:C.callback", "field:C.values"}


LAMBDA_DEFAULTS = b'''
def f():
    return 0


def g():
    return 0


def wrap(h):
    return h


class C:
    def f():
        return 1

    def g():
        return 1

    callback = lambda value=f(): g()

    @wrap(lambda value=g(): f())
    def m(self):
        return 1
'''


async def test_a_lambda_default_reads_the_class_body_and_its_body_does_not(graph, index_file) -> None:
    # A lambda's defaults are evaluated where it is written (the class body); only its body runs later.
    await index_file("recL", "app/l.py", LAMBDA_DEFAULTS, "python")
    await _build(graph)
    edges = {(e["_from"].partition("/")[2], e["_to"].partition("/")[2]) for e in graph.code_edges(CALLS)}
    assert _callers_of(graph, edges, "method:C.f") == {"field:C.callback"}
    assert _callers_of(graph, edges, "method:C.g") == {"method:C.m"}
    assert _callers_of(graph, edges, "function:g") == {"field:C.callback"}
    assert _callers_of(graph, edges, "function:f") == {"method:C.m"}
