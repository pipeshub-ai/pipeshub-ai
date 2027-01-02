"""Java receiver types from the binding that reaches the call.

A receiver `r` in `r.get()` is typed by the latest binding of `r` before the call whose scope holds it: a local of
its block (or `for`, try resource, catch clause, pattern), a parameter of its method, constructor or lambda, then
the enclosing class body's fields, class by class outward (an anonymous or local class sees its method's locals).
Never by another method's same-named parameter: `void f(Request r)` says nothing of `var r = Router.make()` in `g`.
A name bound nowhere on the way is a field of another class body in this file (a same-file base's), if every such
field agrees. `this.x` is the enclosing class's field `x`.

A binding gives its written type, `var x = new T()` gives T, and `var x = F()` / `this.F()` / `T.F()` / `y.F()`
(y typed T where it is read) give `=this.F()` / `=T.F()`, which the builder types from F's declared return type,
recorded in this file's type table as `Owner.F()`. Any other untyped binding (an inferred lambda parameter, a `var`
for-each variable) is bound but untyped: it shadows, and the call gets no type.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.parsers.code_parser.models import AMBIGUOUS_RETURN

if TYPE_CHECKING:
    from tree_sitter import Node

    from app.modules.parsers.code_parser.lang_config import LanguageConfig

__all__ = ["receiver_type", "type_table"]

_BODIES = frozenset({"class_body", "enum_body", "interface_body", "enum_body_declarations", "annotation_type_body"})
_BLOCKS = frozenset({"block", "constructor_body", "switch_block_statement_group", "switch_rule", "lambda_expression",
                     "method_declaration", "constructor_declaration"})
_TYPES = frozenset({"class_declaration", "interface_declaration", "enum_declaration", "record_declaration"})


def _text(node: Node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _walk(root: Node, stop: frozenset[str]) -> list[Node]:
    """Nodes under *root*, not entering node types in *stop*."""
    out, stack = [], list(reversed(root.named_children))
    while stack:
        node = stack.pop()
        out.append(node)
        if node.type not in stop:
            stack.extend(reversed(node.named_children))
    return out


def _nearest(node: Node, types: frozenset[str]) -> Node | None:
    parent = node.parent
    while parent is not None and parent.type not in types:
        parent = parent.parent
    return parent


def _pick(bindings: dict, name: str, at: int) -> tuple[bool, object]:
    """The latest binding of *name* declared before *at* whose scope holds *at*: (found, its type)."""
    best = None
    for start, end, declared, typ in bindings.get(name, ()):
        if start <= at < end and declared <= at and (best is None or declared >= best[0]):
            best = (declared, typ)
    return (True, best[1]) if best else (False, None)


def _jtype(type_node: Node | None, src: bytes) -> str | None:
    """The table's form of a written type: `a.b.Request` and `List<Request>` -> `Request` / `List`; a primitive None."""
    from app.modules.parsers.code_parser.engine import _java_type_name

    if type_node is None:
        return None
    name = _java_type_name(type_node, src).rpartition(".")[2]
    return name if name[:1].isupper() and name != "var" else None


def _value(declared: Node | None, value: Node | None, src: bytes) -> object:
    """A declaration's type: the written one; for `var`, `new T()`'s T or a call to type later (`_call_mark`)."""
    if declared is None or _text(declared, src) != "var":
        return _jtype(declared, src)
    if value is not None and value.type == "object_creation_expression":
        return _jtype(value.child_by_field_name("type"), src)
    return value if value is not None and value.type == "method_invocation" else None


def _bindings(member: Node, src: bytes) -> dict:
    """name -> [(scope start, scope end, declared at, type)] for one member of a class body."""
    out: dict = {}

    def add(name: Node | None, scope: Node | None, at: int, typ: object, end: int | None = None) -> None:
        if name is not None and scope is not None:
            out.setdefault(_text(name, src), []).append((scope.start_byte, end or scope.end_byte, at, typ))

    for node in _walk(member, _BODIES):
        kind = node.type
        if kind in ("formal_parameter", "spread_parameter"):
            owner = node.parent.parent if node.parent is not None else None
            name = node.child_by_field_name("name")
            if name is None:
                declarator = next((c for c in node.named_children if c.type == "variable_declarator"), None)
                name = declarator.child_by_field_name("name") if declarator is not None else None
            typ = node.child_by_field_name("type") or next(
                (c for c in node.named_children if c.type.endswith("type") or c.type == "type_identifier"), None)
            if owner is not None:
                add(name, owner, owner.start_byte, _jtype(typ, src))
        elif kind == "lambda_expression":
            params = node.child_by_field_name("parameters")
            if params is not None and params.type == "identifier":
                add(params, node, node.start_byte, None)
            elif params is not None and params.type == "inferred_parameters":
                for param in params.named_children:
                    add(param, node, node.start_byte, None)
        elif kind == "catch_formal_parameter":
            caught = next((c for c in node.named_children if c.type == "catch_type"), None)
            types = caught.named_children if caught is not None else []
            add(node.child_by_field_name("name"), node.parent, node.parent.start_byte,
                _jtype(types[0], src) if len(types) == 1 else None)   # `catch (A | B e)`: no one type
        elif kind == "resource":   # in scope up to the end of the try body, not in its catch or finally
            statement = _nearest(node, frozenset({"try_with_resources_statement"}))
            body = statement.child_by_field_name("body") if statement is not None else None
            add(node.child_by_field_name("name"), statement, node.start_byte,
                _value(node.child_by_field_name("type"), node.child_by_field_name("value"), src),
                body.end_byte if body is not None else None)
        elif kind == "local_variable_declaration":
            for declarator in (c for c in node.named_children if c.type == "variable_declarator"):
                add(declarator.child_by_field_name("name"), node.parent, node.start_byte,
                    _value(node.child_by_field_name("type"), declarator.child_by_field_name("value"), src))
        elif kind == "enhanced_for_statement":   # in scope from the body: `for (Router r : r.all())` reads the outer r
            body = node.child_by_field_name("body")
            add(node.child_by_field_name("name"), node, body.start_byte if body is not None else node.end_byte,
                _jtype(node.child_by_field_name("type"), src))
        elif kind == "instanceof_expression" and node.child_by_field_name("name") is not None:
            add(node.child_by_field_name("name"), _nearest(node, _BLOCKS), node.start_byte,
                _jtype(node.child_by_field_name("right"), src))
        elif kind == "type_pattern":
            idents = [c for c in node.named_children if c.type == "identifier"]
            typ = [c for c in node.named_children if c.type != "identifier"]
            if idents:
                add(idents[-1], _nearest(node, _BLOCKS), node.start_byte, _jtype(typ[0], src) if typ else None)
    return out


def _fields(body: Node, src: bytes) -> dict[str, str | None]:
    """A class body's fields (enum-body declarations too) and a record's components."""
    out: dict[str, str | None] = {}
    members = [m for c in body.named_children for m in (c.named_children if c.type == "enum_body_declarations" else [c])]
    for field in members:
        if field.type in ("field_declaration", "constant_declaration"):
            for declarator in (c for c in field.named_children if c.type == "variable_declarator"):
                name = declarator.child_by_field_name("name")
                if name is not None:
                    out[_text(name, src)] = _jtype(field.child_by_field_name("type"), src)
    owner = body.parent
    if owner is not None and owner.type == "record_declaration":
        params = owner.child_by_field_name("parameters")
        for param in params.named_children if params is not None else ():
            name = param.child_by_field_name("name")
            if name is not None:
                out[_text(name, src)] = _jtype(param.child_by_field_name("type"), src)
    return out


def _lookup(node: Node, name: str, at: int, src: bytes, scopes: dict, *, fields_only: bool = False,
            depth: int = 0) -> tuple[bool, str | None]:
    """(found, type) of *name* read at *at* inside *node*: members' bindings and class fields outward, then the
    file's agreeing fields. With *fields_only* (`this.x`), the enclosing class body's fields only, else none."""
    parent, child, crossed = node.parent, node, False
    while parent is not None:
        if (parent.type in _BODIES or parent.parent is None) and not fields_only:
            key = ("java", "m", child.start_byte, child.end_byte)
            if key not in scopes:
                scopes[key] = _bindings(child, src)
            found, typ = _pick(scopes[key], name, at)
            if found:
                typ = _resolved(typ, src, scopes, depth)
                # A local captured by a local or anonymous class: its `this` is not the reader's `this`.
                return True, None if crossed and typ and typ.startswith("=this.") else typ
        if parent.type in _BODIES:
            crossed = True
            key = ("java", "f", parent.start_byte, parent.end_byte)
            if key not in scopes:
                scopes[key] = _fields(parent, src)
            if name in scopes[key]:
                return True, scopes[key][name]
            if fields_only:
                break
        parent, child = parent.parent, parent
    if fields_only:   # `this.x`: the enclosing class's field or nothing, never another class's
        return False, None
    root = node
    while root.parent is not None:
        root = root.parent
    if ("java", "all") not in scopes:
        seen: dict[str, set] = {}
        for body in (n for n in _walk(root, frozenset()) if n.type in _BODIES):
            for field, typ in _fields(body, src).items():
                seen.setdefault(field, set()).add(typ)
        scopes[("java", "all")] = {field: next(iter(t)) if len(t) == 1 else None for field, t in seen.items()}
    every = scopes[("java", "all")]
    return name in every, every.get(name)


def _resolved(typ: object, src: bytes, scopes: dict, depth: int) -> str | None:
    """A binding's type, a `var x = ...call...` typed here as the builder's `=` mark."""
    return _call_mark(typ, src, scopes, depth) if typ is not None and not isinstance(typ, str) else typ


def _call_mark(call: Node, src: bytes, scopes: dict, depth: int) -> str | None:
    """`F()` / `this.F()` -> `=this.F()`; `T.F()` (T no binding reaches, a type), `y.F()` (y typed T) and
    `this.y.F()` (field y typed T) -> `=T.F()`. Anything else (a chain, `super.F()`, y untyped) is None."""
    obj, name = call.child_by_field_name("object"), call.child_by_field_name("name")
    if name is None or depth > 4:
        return None
    if obj is None or obj.type == "this":
        return f"=this.{_text(name, src)}()"
    if obj.type == "field_access" and (this := obj.child_by_field_name("object")) is not None \
            and this.type == "this" and (field := obj.child_by_field_name("field")) is not None:
        typ = _lookup(call, _text(field, src), field.start_byte, src, scopes, fields_only=True)[1]
    elif obj.type != "identifier":
        return None
    else:
        head = _text(obj, src)
        found, typ = _lookup(call, head, obj.start_byte, src, scopes, depth=depth + 1)
        if not found:
            typ = head if head[:1].isupper() else None
    return f"={typ}.{_text(name, src)}()" if typ and not typ.startswith("=") else None


def receiver_type(call: Node, src: bytes, scopes: dict, cfg: LanguageConfig, file_wide: str | None) -> str | None:
    """`r.get()`: the binding that reaches the call (module docstring); `this.r.get()`: the class's field. Any
    other receiver (a chain, a qualified name) keeps the file-wide table's answer."""
    obj = call.child_by_field_name("object") if call.type == "method_invocation" else None
    if obj is not None and obj.type == "identifier":
        return _lookup(call, _text(obj, src), obj.start_byte, src, scopes)[1]
    if obj is not None and obj.type == "field_access" and (this := obj.child_by_field_name("object")) is not None \
            and this.type == "this" and (field := obj.child_by_field_name("field")) is not None:
        return _lookup(call, _text(field, src), field.start_byte, src, scopes, fields_only=True)[1]
    return file_wide


def _type_params(node: Node | None, src: bytes) -> set[str]:
    params = node.child_by_field_name("type_parameters") if node is not None else None
    return {_text(c.named_children[0], src) for c in params.named_children
            if c.type == "type_parameter" and c.named_children} if params is not None else set()


def type_table(root: Node, src: bytes, table: dict[str, str], cfg: LanguageConfig) -> None:
    """The core Java table (`Owner owner` fields, parameters, locals), a name written with two types dropped (it
    typed one method's parameter by another's), plus each method's declared return type as `Owner.m()`, for
    `var x = m()`. Overloads that disagree, and a type parameter, give no entry."""
    from app.modules.parsers.code_parser.engine import (
        _collect_type_table_java,
        _nodes_of_types,
    )

    _collect_type_table_java(root, src, table, cfg)
    written: dict[str, set[str]] = {}
    for node in _nodes_of_types(root, cfg, ("field_declaration", "local_variable_declaration", "formal_parameter",
                                            "spread_parameter")):
        typ = _jtype(node.child_by_field_name("type"), src)
        names = [node.child_by_field_name("name")] if node.type in ("formal_parameter", "spread_parameter") else \
            [d.child_by_field_name("name") for d in node.named_children if d.type == "variable_declarator"]
        for name in names:
            if name is not None and typ:
                written.setdefault(_text(name, src), set()).add(typ)
    for name, types in written.items():
        if len(types) > 1:
            table.pop(name, None)
    returns: dict[str, set[str | None]] = {}
    for method in _nodes_of_types(root, cfg, ("method_declaration",)):
        owner = _nearest(method, _TYPES | {"object_creation_expression"})   # an anonymous class's method: skipped
        owner_name = owner.child_by_field_name("name") if owner is not None and owner.type in _TYPES else None
        name = method.child_by_field_name("name")
        if owner_name is None or name is None:
            continue
        declared = method.child_by_field_name("type")
        # `Request[] make()`: not Request (an unknown return still counts against an overload that disagrees)
        typ = None if declared is not None and declared.type == "array_type" else _jtype(declared, src)
        hidden = _type_params(method, src)
        scope = owner
        while scope is not None:
            hidden |= _type_params(scope, src) if scope.type in _TYPES else set()
            scope = scope.parent
        returns.setdefault(f"{_text(owner_name, src)}.{_text(name, src)}()", set()).add(
            None if typ in hidden else typ)
    for key, types in returns.items():
        if len(types) == 1 and None not in types:
            table.setdefault(key, next(iter(types)))
        elif len(types) > 1:
            table.setdefault(key, AMBIGUOUS_RETURN)
