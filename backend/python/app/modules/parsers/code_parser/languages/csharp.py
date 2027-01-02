"""C#: `using` directives, base lists and a type table.

A `using` names a namespace (or, `using static` and an alias, a type), never a
file: it is kept as an IMPORTS_FROM fact with no local name, so it binds no
name when no file resolves it, and the edge builder's C# namespace scope reads
it (`code_graph.resolvers.csharp`).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.parsers.code_parser.models import (
    AMBIGUOUS_RETURN,
    EXPLICIT,
    PendingEdgeFact,
    Relation,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from app.modules.parsers.code_parser.lang_config import LanguageConfig

__all__ = ["GLOBAL_USING", "USING_IN", "heritage", "imports", "modifiers", "receiver_type", "type_table"]

# The context of a `global using`'s fact: it scopes every file of its project, not only its own.
GLOBAL_USING = "global-using"
# The context prefix of a `using` inside a namespace declaration (`namespace:A.B`): C# looks there before the
# enclosing namespace and the compilation unit.
USING_IN = "namespace:"

_NAME_TYPES = frozenset({"identifier", "qualified_name", "generic_name", "alias_qualified_name"})


def _text(node: Node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def type_name(node: Node, src: bytes) -> str:
    """`List<Order>` -> `List`, `Shop.Core.IRepo` -> `IRepo`, `Order[]` and `Order?` -> `Order`."""
    return _text(node, src).split("<")[0].split("[")[0].rstrip("?").strip().rsplit(".", 1)[-1]


def imports(node: Node, src: bytes, out: list[PendingEdgeFact]) -> None:
    """`using A.B;`, `using static A.B.C;`, `using X = A.B.C;`: what the directive names."""
    if node.type != "using_directive":
        return
    target = None
    for i, child in enumerate(node.children):
        if child.is_named and child.type in _NAME_TYPES and node.field_name_for_child(i) != "name":
            target = child
    if target is not None:
        namespace = _declaring_namespace(node, src)
        context = GLOBAL_USING if node.children[0].type == "global" else (
            USING_IN + namespace if namespace else None)
        out.append(PendingEdgeFact(relation=Relation.IMPORTS_FROM, to_name=_text(target, src).split("<")[0],
                                   line=node.start_point[0] + 1, to_kind="record", context=context))


def _declaring_namespace(node: Node, src: bytes) -> str:
    """The namespace whose declaration holds a `using` (`A.B` for `namespace A { namespace B { using X; } }`
    or a `using` after `namespace A.B;`), "" at the compilation unit."""
    names, parent = [], node.parent
    while parent is not None:
        if parent.type == "namespace_declaration" and (name := parent.child_by_field_name("name")) is not None:
            names.append(_text(name, src))
        parent = parent.parent
    if names:
        return ".".join(reversed(names))
    sibling = node.prev_named_sibling
    while sibling is not None and sibling.type != "file_scoped_namespace_declaration":
        sibling = sibling.prev_named_sibling
    name = sibling.child_by_field_name("name") if sibling is not None else None
    return _text(name, src) if name is not None else ""


def _has_modifier(node: Node, src: bytes, word: str) -> bool:
    return any(c.type == "modifier" and _text(c, src) == word for c in node.named_children)


def modifiers(def_node: Node, src: bytes) -> tuple[str, ...]:
    """What resolution needs beyond the kind: `partial` on a type; `extension` and `this:T` on a method
    whose first parameter is `this T x` (callable as `x.M()` on a T)."""
    words = ("partial",) if _has_modifier(def_node, src, "partial") else ()
    params = def_node.child_by_field_name("parameters")
    first = next((c for c in params.named_children if c.type == "parameter"), None) if params else None
    if first is not None and _has_modifier(first, src, "this"):
        extended = first.child_by_field_name("type")
        words += ("extension", *((f"this:{type_name(extended, src)}",) if extended is not None else ()))
    explicit = next((c for c in def_node.named_children if c.type == "explicit_interface_specifier"), None)
    named = explicit.named_children[0] if explicit is not None and explicit.named_children else None
    if named is not None:
        # `Task IHandler.Handle(..)` implements IHandler.Handle; it is no member `Handle` of its own type.
        # With its arity: `IHandler.Handle` beside an `IHandler<T>` base names the plain IHandler (`IHandler`0`).
        words += (f"{EXPLICIT}{type_name(named, src)}`{_type_args(named)}",)
    return words


def heritage(node: Node, src: bytes, out: list[PendingEdgeFact], idx: int) -> None:
    """`class A : Base, IRepo`, `record R(int X) : Base(X)`: every base as INHERITS; the edge
    builder makes it IMPLEMENTS when the base resolves to an interface, as for Java."""
    line = node.start_point[0] + 1
    for base_list in (c for c in node.named_children if c.type == "base_list"):
        for entry in base_list.named_children:
            base = (entry.child_by_field_name("type") or entry
                    if entry.type == "primary_constructor_base_type" else entry)
            if base.type not in _NAME_TYPES:
                continue
            raw = _text(base, src).split("<")[0].strip()
            out.append(PendingEdgeFact(
                relation=Relation.INHERITS, to_name=raw.rsplit(".", 1)[-1], line=line, from_symbol=idx,
                qualified_prefix=raw.rsplit(".", 1)[0] if "." in raw else None, type_args=_type_args(base),
            ))


def _type_args(name: Node) -> int:
    """`IHandler<int, string>` and `Shop.IThing<X>`: 2 and 1; a plain name 0."""
    generic = name.named_children[-1] if name.type == "qualified_name" and name.named_children else name
    args = next((c for c in generic.named_children if c.type == "type_argument_list"), None) \
        if generic.type == "generic_name" else None
    return len(args.named_children) if args is not None else 0


def type_table(root: Node, src: bytes, table: dict[str, str], cfg: LanguageConfig) -> None:
    """Fields, properties, parameters and locals (`T x`, `var x = new T()`): calls on `x` are on T.
    A name declared with two types in the file is left out, as the receiver is then unknown."""
    from app.modules.parsers.code_parser.engine import _nodes_of_types

    seen: dict[str, set[str]] = {}

    def add(name: Node | None, type_node: Node | None) -> None:
        if name is None or type_node is None or type_node.type in ("predefined_type", "implicit_type"):
            return
        declared = type_name(type_node, src)
        if declared[:1].isupper():
            # `IHandler<Paid> h` is IHandler`1: the arity tells IHandler<T> from a plain IHandler.
            arity = _type_args(type_node)
            seen.setdefault(_text(name, src), set()).add(f"{declared}`{arity}" if arity else declared)

    for node in _nodes_of_types(root, cfg, ("variable_declaration", "parameter", "property_declaration")):
        if node.type == "variable_declaration":
            declared = node.child_by_field_name("type")
            for declarator in (c for c in node.named_children if c.type == "variable_declarator"):
                value = next((c for c in declarator.named_children if c.type == "object_creation_expression"), None)
                inferred = value.child_by_field_name("type") if value is not None else None
                add(declarator.child_by_field_name("name"),
                    inferred if declared is not None and declared.type == "implicit_type" else declared)
        else:
            add(node.child_by_field_name("name"), node.child_by_field_name("type"))
    for name, types in seen.items():
        if len(types) == 1:
            table.setdefault(name, next(iter(types)))
    _returns(root, src, table, cfg)


# Receiver types from the binding that reaches the call: Java's scheme (languages/java.py) on C#'s grammar.
# A local of its block (`for`, `using`, `foreach`, `catch`, a pattern, `out T x`), a parameter of its method, local
# function, accessor or lambda, then the enclosing type's fields and properties (and primary-constructor parameters),
# type by type outward; then a same-file type's member, if every one so named agrees. Never another member's
# parameter. Top-level statements are one scope. `var x = new T()` is T; `var x = [await] F()` / `this.F()` /
# `T.F()` / `y.F()` give `=this.F()` / `=T.F()` (`#await` when awaited), typed by the builder from F's declared
# return type, recorded in the type table as `Owner.F()` (and `Owner.F()#await`, what its `Task<T>` holds).
_BODIES = frozenset({"declaration_list"})
_BLOCKS = frozenset({"block", "switch_section", "lambda_expression", "method_declaration", "constructor_declaration",
                     "local_function_statement", "arrow_expression_clause", "accessor_declaration",
                     "switch_expression_arm"})
_TYPES = frozenset({"class_declaration", "struct_declaration", "interface_declaration", "record_declaration",
                    "record_struct_declaration"})
_TASKS = frozenset({"Task", "ValueTask"})


def _walk(root: Node, stop: frozenset[str]) -> list[Node]:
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


def _ctype(type_node: Node | None, src: bytes) -> str | None:
    """The table's form of a written type: `IHandler<Paid>` -> IHandler`1; a predefined, `var` or lowercase None."""
    if type_node is None or type_node.type in ("predefined_type", "implicit_type"):
        return None
    declared = type_name(type_node, src)
    if not declared[:1].isupper():
        return None
    arity = _type_args(type_node)
    return f"{declared}`{arity}" if arity else declared


def _value(declared: Node | None, value: Node | None) -> object:
    """A declaration's type: the written one; for `var`, `new T()`'s T, or a call to type later (`_call_mark`)."""
    if declared is None or declared.type != "implicit_type":
        return declared
    if value is not None and value.type == "object_creation_expression":
        return value.child_by_field_name("type")
    return value if value is not None and value.type in ("invocation_expression", "await_expression") else None


def _bindings(member: Node, src: bytes) -> dict:
    """name -> [(scope start, scope end, declared at, type node | call node | None)] for one member."""
    out: dict = {}

    def add(name: Node | None, scope: Node | None, at: int, typ: object) -> None:
        if name is not None and scope is not None:
            if scope.type == "global_statement":   # top-level statements share one scope
                scope = scope.parent
            out.setdefault(_text(name, src), []).append((scope.start_byte, scope.end_byte, at, typ))

    for node in _walk(member, _BODIES):
        kind = node.type
        if kind == "parameter" and node.parent is not None and node.parent.type == "parameter_list":
            owner = node.parent.parent
            if owner is not None and owner.type not in (*_TYPES, "delegate_declaration"):
                add(node.child_by_field_name("name"), owner, owner.start_byte, node.child_by_field_name("type"))
        elif kind == "implicit_parameter":
            add(node, node.parent, node.parent.start_byte, None)
        elif kind == "variable_declaration":
            statement = node.parent
            if statement is None or statement.type in ("field_declaration", "event_field_declaration"):
                continue
            scope = statement.parent if statement.type == "local_declaration_statement" else statement
            for declarator in (c for c in node.named_children if c.type == "variable_declarator"):
                value = next((c for c in declarator.named_children
                              if c.type not in ("identifier", "bracketed_argument_list", "tuple_pattern")), None)
                add(declarator.child_by_field_name("name"), scope, node.start_byte,
                    _value(node.child_by_field_name("type"), value))
                for pattern in (c for c in declarator.named_children if c.type == "tuple_pattern"):
                    # `var (r, s) = Pair();`: each name bound, untyped (it shadows a field)
                    for name in (n for n in [pattern, *_walk(pattern, frozenset())] if n.type == "tuple_pattern"):
                        for ident in name.children_by_field_name("name"):
                            add(ident, scope, node.start_byte, None)
        elif kind == "foreach_statement":   # in scope from the body: `foreach (Router r in r.All())` reads the outer r
            left, body = node.child_by_field_name("left"), node.child_by_field_name("body")
            at = body.start_byte if body is not None else node.end_byte
            if left is not None and left.type == "identifier":
                add(left, node, at, node.child_by_field_name("type"))
            elif left is not None and left.type == "tuple_pattern":   # `foreach (var (r, s) in pairs)`: untyped
                for pattern in (n for n in [left, *_walk(left, frozenset())] if n.type == "tuple_pattern"):
                    for ident in pattern.children_by_field_name("name"):
                        add(ident, node, at, None)
        elif kind == "accessor_declaration" and any(c.type in ("set", "init", "add", "remove") for c in node.children):
            # the implicit `value`: the property's (indexer's, event's) type, never a same-named field
            declaration = node.parent.parent if node.parent is not None else None
            if declaration is not None:
                out.setdefault("value", []).append((node.start_byte, node.end_byte, node.start_byte,
                                                    declaration.child_by_field_name("type")))
        elif kind == "catch_declaration":
            add(node.child_by_field_name("name"), node.parent, node.parent.start_byte, node.child_by_field_name("type"))
        elif kind in ("declaration_pattern", "declaration_expression", "recursive_pattern"):
            add(node.child_by_field_name("name"), _nearest(node, _BLOCKS), node.start_byte,
                node.child_by_field_name("type"))
        elif kind in ("from_clause", "let_clause", "join_clause"):
            query = _nearest(node, frozenset({"query_expression"}))
            # `from r in r.All()`: the collection reads the outer r; the query variable binds after it
            at = node.end_byte if kind == "from_clause" else query.start_byte if query is not None else 0
            add(node.child_by_field_name("name"), query, at, None)
    return out


def _fields(body: Node, src: bytes, *, params: bool = True) -> dict[str, str | None]:
    """A type body's fields, events and properties, and its primary-constructor parameters (with *params*; a
    record's are always in, they are its properties)."""
    out: dict[str, str | None] = {}
    for member in body.named_children:
        if member.type in ("field_declaration", "event_field_declaration"):
            for declaration in (c for c in member.named_children if c.type == "variable_declaration"):
                for declarator in (c for c in declaration.named_children if c.type == "variable_declarator"):
                    name = declarator.child_by_field_name("name")
                    if name is not None:
                        out[_text(name, src)] = _ctype(declaration.child_by_field_name("type"), src)
        elif member.type == "property_declaration" and (name := member.child_by_field_name("name")) is not None:
            out[_text(name, src)] = _ctype(member.child_by_field_name("type"), src)
    owner = body.parent
    if owner is None or not (params or owner.type in ("record_declaration", "record_struct_declaration")):
        return out
    parameters = next((c for c in owner.named_children if c.type == "parameter_list"), None)
    for param in parameters.named_children if parameters is not None else ():
        name = param.child_by_field_name("name")
        if name is not None:
            out.setdefault(_text(name, src), _ctype(param.child_by_field_name("type"), src))
    return out


def _lookup(node: Node, name: str, at: int, src: bytes, scopes: dict, *, fields_only: bool = False,
            depth: int = 0) -> tuple[bool, str | None]:
    """(found, type) of *name* read at *at* inside *node* (Java's `_lookup`)."""
    parent, child = node.parent, node
    while parent is not None:
        if (parent.type in _BODIES or parent.parent is None) and not fields_only:
            member = parent if parent.parent is None else child   # the compilation unit: its top-level statements
            key = ("csharp", "m", member.start_byte, member.end_byte)
            if key not in scopes:
                scopes[key] = _bindings(member, src)
            found, typ = _pick(scopes[key], name, at)
            if found:
                return True, _resolved(typ, src, scopes, depth)
        if parent.type in _BODIES and parent.parent is not None and parent.parent.type in _TYPES:
            key = ("csharp", "f", parent.start_byte, parent.end_byte, fields_only)
            if key not in scopes:   # `this.r` is never a class's primary-constructor parameter
                scopes[key] = _fields(parent, src, params=not fields_only)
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
    if ("csharp", "all") not in scopes:
        seen: dict[str, set] = {}
        for body in (n for n in _walk(root, frozenset()) if n.type in _BODIES):
            for field, typ in _fields(body, src).items():
                seen.setdefault(field, set()).add(typ)
        scopes[("csharp", "all")] = {field: next(iter(t)) if len(t) == 1 else None for field, t in seen.items()}
    every = scopes[("csharp", "all")]
    return name in every, every.get(name)


def _resolved(typ: object, src: bytes, scopes: dict, depth: int) -> str | None:
    if typ is None:
        return None
    if typ.type in ("invocation_expression", "await_expression"):
        return _call_mark(typ, src, scopes, depth)
    return _ctype(typ, src)


def _call_mark(value: Node, src: bytes, scopes: dict, depth: int) -> str | None:
    """`[await] F()` / `this.F()` -> `=this.F()`; `T.F()` (T no binding reaches, a type), `y.F()` (y typed T) and
    `this.y.F()` -> `=T.F()`; awaited, `#await` added. `await x.F().ConfigureAwait(false)` is `x.F()` awaited.
    Anything else (a chain, `base.F()`, y untyped) is None."""
    awaited = value.type == "await_expression"
    call = value.named_children[0] if awaited and value.named_children else value
    if call.type != "invocation_expression" or depth > 4:
        return None
    function = call.child_by_field_name("function")
    if awaited and function is not None and function.type == "member_access_expression" \
            and _text(function.child_by_field_name("name"), src) == "ConfigureAwait" \
            and (inner := function.child_by_field_name("expression")) is not None \
            and inner.type == "invocation_expression":
        call, function = inner, inner.child_by_field_name("function")
    suffix = "#await" if awaited else ""
    if function is not None and function.type in ("identifier", "generic_name"):
        called = type_name(function, src)
        block = _nearest(call, frozenset({"block"}))
        while block is not None:   # a local function of that name is the callee, not the type's method
            if any(c.type == "local_function_statement" and (n := c.child_by_field_name("name")) is not None
                   and _text(n, src) == called for c in block.named_children):
                return None
            block = _nearest(block, frozenset({"block"}))
        return f"=this.{called}(){suffix}"
    if function is None or function.type != "member_access_expression":
        return None
    name, obj = function.child_by_field_name("name"), function.child_by_field_name("expression")
    if name is None or obj is None:
        return None
    method = type_name(name, src)
    if obj.type in ("this", "this_expression"):
        return f"=this.{method}(){suffix}"
    if obj.type == "member_access_expression" and (this := obj.child_by_field_name("expression")) is not None \
            and this.type in ("this", "this_expression") and (field := obj.child_by_field_name("name")) is not None:
        typ = _lookup(call, _text(field, src), field.start_byte, src, scopes, fields_only=True)[1]
    elif obj.type not in ("identifier", "generic_name"):
        return None
    else:
        found, typ = _lookup(call, type_name(obj, src), obj.start_byte, src, scopes, depth=depth + 1) \
            if obj.type == "identifier" else (False, None)
        if not found:
            typ = _ctype(obj, src)
    return f"={typ}.{method}(){suffix}" if typ and not typ.startswith("=") else None


def receiver_type(call: Node, src: bytes, scopes: dict, cfg: LanguageConfig, file_wide: str | None) -> str | None:
    """`r.Get()`: the binding that reaches the call; `this.r.Get()`: the type's member. Any other receiver keeps
    the file-wide table's answer."""
    function = call.child_by_field_name("function") if call.type == "invocation_expression" else None
    obj = function.child_by_field_name("expression") if function is not None \
        and function.type == "member_access_expression" else None
    if obj is not None and (name := function.child_by_field_name("name")) is not None and name.type == "generic_name":
        # shortcut: the engine records `x.M<T>()` as receiver `M<`, name `T`; typing `x` would link `T` on x's
        # type. Keep today's answer until that fact is fixed (an adjacent item).
        return file_wide
    if obj is not None and obj.type == "identifier":
        return _lookup(call, _text(obj, src), obj.start_byte, src, scopes)[1]
    if obj is not None and obj.type == "member_access_expression" \
            and (this := obj.child_by_field_name("expression")) is not None \
            and this.type in ("this", "this_expression") and (field := obj.child_by_field_name("name")) is not None:
        return _lookup(call, _text(field, src), field.start_byte, src, scopes, fields_only=True)[1]
    return file_wide


def _type_params(node: Node, src: bytes) -> set[str]:
    params = next((c for c in node.named_children if c.type == "type_parameter_list"), None)
    return {_text(name, src) for c in params.named_children if c.type == "type_parameter"
            and (name := c.child_by_field_name("name")) is not None} if params is not None else set()


def _returns(root: Node, src: bytes, table: dict[str, str], cfg: LanguageConfig) -> None:
    """`Owner.M()` -> M's declared return type, and `Owner.M()#await` -> what its `Task<T>` / `ValueTask<T>` holds.
    Overloads that disagree, and a type parameter, give no entry."""
    from app.modules.parsers.code_parser.engine import _nodes_of_types

    found: dict[str, set[str | None]] = {}
    for method in _nodes_of_types(root, cfg, ("method_declaration",)):
        owner = _nearest(method, _TYPES)
        owner_name = owner.child_by_field_name("name") if owner is not None else None
        name = method.child_by_field_name("name")
        returns = method.child_by_field_name("returns") or method.child_by_field_name("type")
        if owner_name is None or name is None or returns is None:
            continue
        hidden = _type_params(method, src)
        scope = owner
        while scope is not None:
            hidden |= _type_params(scope, src) if scope.type in _TYPES else set()
            scope = scope.parent
        key = f"{_text(owner_name, src)}.{_text(name, src)}()"
        # `Request[] M()`: not Request (an unknown return still counts against an overload that disagrees)
        outer = None if returns.type == "array_type" else _ctype(returns, src)
        found.setdefault(key, set()).add(None if type_name(returns, src) in hidden else outer)
        args = next((c for c in returns.named_children if c.type == "type_argument_list"), None) \
            if returns.type == "generic_name" else None
        inner = args.named_children[0] if outer and outer.split("`")[0] in _TASKS and args is not None \
            and len(args.named_children) == 1 else None
        found.setdefault(key + "#await", set()).add(
            None if inner is None or inner.type == "array_type" or type_name(inner, src) in hidden
            else _ctype(inner, src))
    for key, types in found.items():
        if len(types) == 1 and None not in types:
            table.setdefault(key, next(iter(types)))
        elif len(types) > 1:
            table.setdefault(key, AMBIGUOUS_RETURN)
