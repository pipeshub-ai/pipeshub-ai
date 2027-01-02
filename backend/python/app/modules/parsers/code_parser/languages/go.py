"""Go receiver types from the declaration that reaches the call.

Go scopes are blocks, and a name's scope starts after its declaration. A receiver `r` in `r.GET()` is typed by the
nearest declaration of `r` before the call, block by block outward, then the enclosing function's receiver,
parameters and named results (a closure that does not bind `r` sees its outer function's), then this file's
package-level `var`s. Never by another function's same-named parameter: `func users(r *http.Request)` says nothing
of `r := gin.Default()` in `main`.

A declaration gives its written type (`var c Client`), a literal's type (`&T{}`, `T{}`, `new(T)`), or `=F()` /
`=pkg.F()` for a value from a plain function call (`x := F(..)`, `x, err := pkg.F(..)`), which the builder types
from the callee's declared first result. Any other binding (`:=` from a method, `range`, `case v := <-ch`, a
type-switch alias, a local `type`) is bound but untyped: it shadows, and the call gets `=`, which the builder
leaves unresolved (never the imported package of that name). A call whose function or package name a local binding
reaches is not typed (`newT := func() *U {..}; x := newT()`), nor a written or literal type a local name reaches
(`type T = U; x := T{}`). A `var`/`const` name is visible after its own spec, so a grouped `var (..)` sees its earlier
specs.
"""
from __future__ import annotations

from bisect import bisect_left
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tree_sitter import Node

    from app.modules.parsers.code_parser.lang_config import LanguageConfig

__all__ = ["receiver_type", "type_table"]

_FUNCS = frozenset({"function_declaration", "method_declaration", "func_literal"})
_MISSING = object()
_PACKAGE = ("go", "package")   # the scopes cache's key for this file's package-level vars
_WRITTEN, _LITERAL = -1, -2    # positions of a written type (`var c T`) and a literal's (`&T{}`), resolved in scope
_BOUND = "="                   # a binding with no type the builder can use


def _text(node: Node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _typed(type_node: Node | None, src: bytes) -> str | None:
    """A named type (`*Client` -> Client, `rest.Config`); a builtin, `map[..]` or `func(..)` is None."""
    from app.modules.parsers.code_parser.engine import _GO_BUILTIN_TYPES, _go_type_name

    if type_node is None:
        return None
    name = _go_type_name(type_node, src)
    if name in _GO_BUILTIN_TYPES or not all(part.isidentifier() for part in name.split(".")):
        return None
    return name


def _idents(node: Node | None) -> list[Node]:
    if node is None:
        return []
    if node.type == "identifier":
        return [node]
    return [c for c in node.named_children if c.type == "identifier"]


def _literal_type(value: Node, src: bytes) -> str | None:
    """`&T{..}`, `T{..}`, `new(T)`: T, the value's own written type."""
    if value.type == "unary_expression" and _text(value, src).startswith("&"):
        value = value.child_by_field_name("operand") or value
    if value.type == "composite_literal":
        return _typed(value.child_by_field_name("type"), src)
    if value.type == "call_expression" and _text(value.child_by_field_name("function"), src) == "new":
        args = value.child_by_field_name("arguments")
        return _typed(args.named_children[0], src) if args is not None and args.named_children else None
    return None


def _value(values: list[Node], names: int, k: int, src: bytes) -> str | tuple[Node, int] | None:
    """What the k-th of *names* names is bound to: a type, (a call, its result position) for the builder, or None."""
    if len(values) == names:
        value, position = values[k], 0
    elif len(values) == 1:   # `x, err := F()`: x is F's result 0, err its result 1
        value, position = values[0], k
    else:
        return None
    if position == 0 and _literal_type(value, src):
        return value, _LITERAL
    return (value, position) if value.type == "call_expression" else None


def _declare(stmt: Node, src: bytes, here: set[str], reuse: dict, add) -> None:  # noqa: ANN001
    """Calls add(name, value) for each name *stmt* (a statement or clause header) declares in its scope."""
    kind = stmt.type
    if kind == "short_var_declaration":
        left = _idents(stmt.child_by_field_name("left"))
        right = stmt.child_by_field_name("right")
        values = right.named_children if right is not None else []
        for k, ident in enumerate(left):
            name = _text(ident, src)
            if name == "_" or (len(left) > 1 and (name in here or name in reuse)):
                continue   # `r, err := f()` assigns an r this scope already declared
            add(name, _value(values, len(left), k, src))
    elif kind in ("var_declaration", "const_declaration"):
        for spec in _specs(stmt):
            names = [c for c in spec.named_children if c.type == "identifier"]
            typ = spec.child_by_field_name("type")
            value = spec.child_by_field_name("value")
            values = value.named_children if value is not None else []
            for k, ident in enumerate(names):   # visible after its own spec (the lookup compares the use's offset)
                if spec.type != "var_spec":
                    add(_text(ident, src), None, spec.end_byte)
                else:
                    add(_text(ident, src), (typ, _WRITTEN) if typ is not None else _value(values, len(names), k, src),
                        spec.end_byte)
    elif kind == "type_declaration":
        for spec in stmt.named_children:
            if spec.type in ("type_spec", "type_alias") and (name := spec.child_by_field_name("name")) is not None:
                add(_text(name, src), None)
    elif kind == "for_clause":
        init = stmt.child_by_field_name("initializer")
        if init is not None:
            _declare(init, src, here, reuse, add)
    elif kind in ("range_clause", "receive_statement"):
        left = stmt.child_by_field_name("left")
        if left is not None and any(c.type == ":=" for c in stmt.children):
            for ident in _idents(left):
                add(_text(ident, src), None)
    elif kind == "expression_list" and stmt.parent is not None and stmt.parent.type == "type_switch_statement" \
            and stmt == stmt.parent.child_by_field_name("alias"):
        for ident in _idents(stmt):
            add(_text(ident, src), None)


def _specs(decl: Node) -> list[Node]:
    """A `var`/`const` declaration's specs, grouped (`var (...)`) or not."""
    specs = [c for c in decl.named_children if c.type in ("var_spec", "const_spec")]
    return specs + [c for group in decl.named_children if group.type in ("var_spec_list", "const_spec_list")
                    for c in group.named_children if c.type in ("var_spec", "const_spec")]


def _params(fn: Node, src: bytes, scopes: dict) -> dict[str, str | None]:
    """A function's receiver, parameters and named results."""
    key = ("go", "params", fn.start_byte, fn.end_byte)
    if key not in scopes:
        out: dict[str, str | None] = {}
        for field in ("receiver", "parameters", "result"):
            plist = fn.child_by_field_name(field)
            for p in (plist.named_children if plist is not None and plist.type == "parameter_list" else ()):
                if p.type in ("parameter_declaration", "variadic_parameter_declaration"):
                    typ = _typed(p.child_by_field_name("type"), src)
                    for ident in p.named_children:
                        if ident.type == "identifier":
                            out[_text(ident, src)] = typ
        scopes[key] = out
    return scopes[key]


def _declarations(parent: Node, src: bytes, scopes: dict) -> dict[str, tuple[list[int], list]]:
    """name -> (start bytes, values) of the declarations among *parent*'s children, in source order."""
    key = ("go", "block", parent.start_byte, parent.end_byte, parent.type)
    if key not in scopes:
        grand = parent.parent
        fn = grand if parent.type == "block" else grand.parent if parent.type == "statement_list" and grand else None
        # A function body's top level shares its scope with the parameters: `c, err := c.Clone()` reuses `c`.
        reuse = _params(fn, src, scopes) if fn is not None and fn.type in _FUNCS and (
            parent.type == "block" or grand.type == "block") else {}
        found: dict[str, tuple[list[int], list]] = {}
        for stmt in parent.named_children:
            def add(name: str, value: str | tuple | None, start: int = stmt.start_byte) -> None:
                starts, values = found.setdefault(name, ([], []))
                starts.append(start)
                values.append(value)
            _declare(stmt, src, found.keys(), reuse, add)
        scopes[key] = found
    return scopes[key]


def _lookup(node: Node, name: str, src: bytes, scopes: dict) -> object:
    """What the nearest declaration of *name* reaching *node* binds it to, or _MISSING (no function scope binds it)."""
    child, parent = node, node.parent
    while parent is not None and parent.type != "source_file":
        if parent.type in _FUNCS:
            found = _params(parent, src, scopes).get(name, _MISSING)
            if found is not _MISSING:
                return found
        else:
            starts, values = _declarations(parent, src, scopes).get(name, ((), ()))
            # Declared in an earlier statement only; in a `var`/`const` declaration, in an earlier spec.
            at = bisect_left(starts, node.start_byte if child.type in ("var_declaration", "const_declaration")
                             else child.start_byte)
            if at:
                return values[at - 1]
        child, parent = parent, parent.parent
    return _MISSING


def _call_mark(call: Node, position: int, src: bytes, scopes: dict) -> str | None:
    """`=F()` / `=pkg.F()` (`=F()#k` for result k > 0) for a value from a plain function call, unless a local binding
    shadows F or pkg."""
    key = ("go", "call", call.start_byte, call.end_byte, position)
    if key not in scopes:
        fn = call.child_by_field_name("function")
        operand = fn.child_by_field_name("operand") if fn is not None and fn.type == "selector_expression" else None
        if fn is not None and fn.type == "identifier":
            head = called = _text(fn, src)
        elif operand is not None and operand.type == "identifier":
            head, called = _text(operand, src), _text(fn, src)
        else:
            head = called = None
        mark = f"={called}()" + (f"#{position}" if position else "")
        # `var New = func() *U {..}` at package level: a function value, not the package's (or another's) func New.
        scopes[key] = mark if head and _lookup(call, head, src, scopes) is _MISSING \
            and head not in _package_bindings(call, src, scopes) else None
    return scopes[key]


def _resolved(value: str | tuple[Node, int] | None, src: bytes, scopes: dict) -> str | None:
    if value is None or isinstance(value, str):
        return value
    node, position = value
    if position >= 0:
        return _call_mark(node, position, src, scopes)
    name = _typed(node, src) if position == _WRITTEN else _literal_type(node, src)
    # `type T = U; x := T{}`: a local name the type's head reaches is not the package's type.
    return name if name and _lookup(node, name.partition(".")[0], src, scopes) is _MISSING else None


def _package_bindings(node: Node, src: bytes, scopes: dict) -> dict[str, list]:
    """name -> values of this file's package-level `var`s, `const`s and `type`s (the last two untyped)."""
    if _PACKAGE not in scopes:
        root = node
        while root.parent is not None:
            root = root.parent
        found: dict[str, list] = {}
        for decl in root.named_children:
            if decl.type in ("var_declaration", "const_declaration", "type_declaration"):
                _declare(decl, src, set(), {}, lambda n, v, *_: found.setdefault(n, []).append(v))
        scopes[_PACKAGE] = found
    return scopes[_PACKAGE]


def _package_var(root: Node, name: str, src: bytes, scopes: dict) -> str | None:
    """*name*'s type from this file's package-level `var`s, when they give it one."""
    types = {_resolved(v, src, scopes) for v in _package_bindings(root, src, scopes).get(name, ())}
    return types.pop() if len(types) == 1 else None


def receiver_type(call: Node, src: bytes, scopes: dict, cfg: LanguageConfig, file_wide: str | None) -> str | None:
    """A member call's receiver type: a type, `=F()`/`=pkg.F()` for the builder, or None. A receiver that is not a
    plain name (`a.b.M()`, `f().M()`) keeps *file_wide*, the file table's guess."""
    target = call.child_by_field_name("function") if call.type == "call_expression" else call
    operand = target.child_by_field_name("operand") if target is not None and target.type == "selector_expression" \
        else None
    if operand is not None and operand.type == "call_expression":   # `A().M()`: not when a local shadows A
        return file_wide if _call_mark(operand, 0, src, scopes) else None
    if operand is None or operand.type != "identifier":
        return file_wide
    name = _text(operand, src)
    found = _lookup(call, name, src, scopes)
    if found is not _MISSING:
        return _resolved(found, src, scopes) or _BOUND
    root = call
    while root.parent is not None:
        root = root.parent
    return _package_var(root, name, src, scopes)


def type_table(root: Node, src: bytes, table: dict[str, str], cfg: LanguageConfig) -> None:
    """The core Go table, plus `F()` -> each top-level function's first result type and `F()#k` -> its result k,
    which the builder reads for a receiver `=F()` / `=F()#k`. A slice, a builtin, or one of the function's type
    parameters (`func Ptr[T any]() *T`) is none."""
    from app.modules.parsers.code_parser.engine import _collect_type_table_go

    _collect_type_table_go(root, src, table, cfg)
    results: dict[str, set[str | None]] = {}
    for fn in root.named_children:
        if fn.type != "function_declaration" or fn.child_by_field_name("name") is None:
            continue
        result = fn.child_by_field_name("result")
        if result is None:
            continue
        if result.type == "parameter_list":   # `(*T, error)`, `(a, b *T)`: one position per name
            types = [p.child_by_field_name("type") for p in result.named_children if p.type == "parameter_declaration"
                     for _ in range(max(1, sum(c.type == "identifier" for c in p.named_children)))]
        else:
            types = [result]
        params = fn.child_by_field_name("type_parameters")
        generic = {_text(i, src) for d in params.named_children for i in d.named_children
                   if i.type == "identifier"} if params is not None else set()
        name = _text(fn.child_by_field_name("name"), src)
        for k, node in enumerate(types):
            typ = _typed(node, src) if node is not None and not _text(node, src).startswith("[") else None
            results.setdefault(f"{name}()" + (f"#{k}" if k else ""), set()).add(None if typ in generic else typ)
    for key, types in results.items():
        if len(types) == 1 and None not in types:
            table.setdefault(key, types.pop())
