"""PHP: `use` imports, extends / implements / trait uses, and a type table.

`use A\\B\\C;` imports the class C: an IMPORTS_FROM to the fully qualified name
(the file declaring it) and an IMPORTS of C qualified by that name, bound under
its alias when it has one. Only the item imported is an import; the namespace
segments before it are not (the answer key's rule).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.parsers.code_parser.models import (
    AMBIGUOUS_RETURN,
    LATE_STATIC_RETURN,
    PendingEdgeFact,
    Relation,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from app.modules.parsers.code_parser.lang_config import LanguageConfig

__all__ = ["heritage", "imports", "receiver_type", "type_table"]

_NAMES = frozenset({"name", "qualified_name"})


def _text(node: Node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _split(qualified: str) -> tuple[str, str | None]:
    """`\\App\\Models\\User` -> (`User`, `App\\Models`)."""
    prefix, _, name = qualified.strip().lstrip("\\").rpartition("\\")
    return name, prefix or None


def imports(node: Node, src: bytes, out: list[PendingEdgeFact]) -> None:
    """`use A\\B;`, `use A\\B as C;`, `use A\\{B, C as D};`, `use function A\\f;`."""
    if node.type != "namespace_use_declaration":
        return
    line = node.start_point[0] + 1
    group = next((c for c in node.named_children if c.type == "namespace_name"), None)
    base = _text(group, src).lstrip("\\") + "\\" if group is not None else ""
    for clause in (c for root in node.named_children
                   for c in ([root] if root.type == "namespace_use_clause" else root.named_children)
                   if c.type == "namespace_use_clause"):
        alias = clause.child_by_field_name("alias")
        target = next((c for c in clause.named_children if c.type in _NAMES
                       and (alias is None or c.start_byte != alias.start_byte)), None)
        if target is None:
            continue
        qualified = base + _text(target, src).lstrip("\\")
        name, _ = _split(qualified)
        out.append(PendingEdgeFact(relation=Relation.IMPORTS_FROM, to_name=qualified, line=line, to_kind="record"))
        out.append(PendingEdgeFact(relation=Relation.IMPORTS, to_name=name, line=line, to_kind="block",
                                   qualified_prefix=qualified,
                                   local_name=_text(alias, src) if alias is not None else None))


def heritage(node: Node, src: bytes, out: list[PendingEdgeFact], idx: int) -> None:
    """`extends`, `implements` and, in the body, `use Trait;`."""
    line = node.start_point[0] + 1
    body = node.child_by_field_name("body")
    clauses = [(c, Relation.INHERITS) for c in node.named_children if c.type == "base_clause"]
    clauses += [(c, Relation.IMPLEMENTS) for c in node.named_children if c.type == "class_interface_clause"]
    clauses += [(c, Relation.INHERITS) for c in (body.named_children if body is not None else ())
                if c.type == "use_declaration"]
    for clause, relation in clauses:
        for item in (c for c in clause.named_children if c.type in _NAMES):
            name, prefix = _split(_text(item, src))
            out.append(PendingEdgeFact(relation=relation, to_name=name, line=line, from_symbol=idx,
                                       qualified_prefix=prefix))


def _type(node: Node | None, src: bytes) -> str | None:
    """`?User`, `\\App\\User` -> `User`; a builtin, union or intersection type -> None."""
    if node is None:
        return None
    if node.type == "optional_type":
        node = next(iter(node.named_children), None)
        if node is None:
            return None
    if node.type != "named_type":
        return None
    name, _ = _split(_text(node, src))
    return name if name[:1].isupper() else None


def type_table(root: Node, src: bytes, table: dict[str, str], cfg: LanguageConfig) -> None:
    """Typed properties (`$this->repo`), parameters (`$repo`, and `$this->repo` when promoted) and
    `$x = new T()`. A name given two types in the file is left out."""
    from app.modules.parsers.code_parser.engine import _nodes_of_types

    seen: dict[str, set[str]] = {}

    def add(key: str, declared: str | None) -> None:
        if declared:
            seen.setdefault(key, set()).add(declared)

    for node in _nodes_of_types(root, cfg, ("property_declaration", "simple_parameter",
                                            "property_promotion_parameter", "assignment_expression")):
        if node.type == "property_declaration":
            declared = _type(node.child_by_field_name("type"), src)
            for element in (c for c in node.named_children if c.type == "property_element"):
                var = element.child_by_field_name("name")
                if var is not None:
                    add("$this->" + _text(var, src).lstrip("$"), declared)
        elif node.type in ("simple_parameter", "property_promotion_parameter"):
            var = node.child_by_field_name("name")
            declared = _type(node.child_by_field_name("type"), src)
            if var is not None:
                add(_text(var, src), declared)
                if node.type == "property_promotion_parameter":
                    add("$this->" + _text(var, src).lstrip("$"), declared)
        else:
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if left is not None and left.type == "variable_name" and right is not None \
                    and right.type == "object_creation_expression":
                created = next((c for c in right.named_children if c.type in _NAMES), None)
                if created is not None:
                    name, _ = _split(_text(created, src))
                    add(_text(left, src), name if name[:1].isupper() else None)
    for key, types in seen.items():
        if len(types) == 1:
            table.setdefault(key, next(iter(types)))
    _returns(root, src, table, cfg)


# Receiver types from the bindings that reach the call. PHP scopes are functions: a `$r` in `$r->get()` is
# typed by its function's (method's, closure's, arrow fn's) bindings before the call, when they agree on one type:
# a typed parameter, `$r = new T()`, `catch (T $r)`, a copy `$r = $y` (what `$y` is there), and `$r = $this->f()` /
# `self::f()` / `static::f()` / `T::f()` / `$y->f()` (`$y` typed T) / `$this->p->f()` (property p typed T) / `f()`,
# which give `=this.f()` / `=T.f()` / `=f()` for the builder to type from f's declared return type (the type
# table's `Owner.f()` / `f()`). Any other
# binding (an untyped parameter, a foreach or `list()` target, another value) is untyped: the call gets no type.
# `$r = null` binds nothing. An arrow fn sees its outer function; a closure only the names its `use (...)` lists,
# and a closure's write to a `use (&$r)` name binds the outer `$r` too. Top-level code reads its own bindings.
_FUNCS = frozenset({"function_definition", "method_declaration", "anonymous_function", "arrow_function"})
_STOP = _FUNCS | {"class_declaration", "anonymous_class", "interface_declaration", "trait_declaration",
                  "enum_declaration"}
_CLASSES = frozenset({"class_declaration", "interface_declaration", "trait_declaration", "enum_declaration"})
_ASSIGNMENTS = frozenset({"assignment_expression", "reference_assignment_expression"})
_CALLS = frozenset({"member_call_expression", "nullsafe_member_call_expression", "scoped_call_expression",
                    "function_call_expression", "variable_name"})


def _walk(root: Node, stop: frozenset[str]) -> list[Node]:
    out, stack = [], list(reversed(root.named_children))
    while stack:
        node = stack.pop()
        out.append(node)
        if node.type not in stop:
            stack.extend(reversed(node.named_children))
    return out


def _by_ref_uses(closure: Node, src: bytes) -> set[str]:
    use = next((c for c in closure.named_children if c.type == "anonymous_function_use_clause"), None)
    return {_text(c, src).lstrip("&").strip() for c in use.named_children if c.type == "by_ref"} \
        if use is not None else set()


def _bindings(scope: Node, src: bytes) -> dict:
    """name -> [(declared at, type | value node to type later | None)] in one function (or the program)."""
    out: dict = {}

    names: set[str] | None = None   # set while scanning a closure: only its `use (&$r)` names are written

    def add(var: Node | None, at: int, typ: object) -> None:
        if var is not None and var.type == "variable_name" and (names is None or _text(var, src) in names):
            out.setdefault(_text(var, src), []).append((at, typ))

    def assign(node: Node) -> None:
        # A write is seen after the whole assignment: `$r = $r->with()` reads the `$r` before it.
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if right is None or right.type == "null":
            return   # `$x = null;` before the real value
        if left is not None and left.type == "list_literal":   # `[$a, [$b], 'k' => $c] = ...`: each write untyped
            for var in _walk(left, frozenset()):
                add(var, node.end_byte, None)
            return
        typ: object = None
        if node.type == "reference_assignment_expression":
            pass   # `$r =& $y`: an alias, untyped
        elif right.type == "object_creation_expression":
            created = next((c for c in right.named_children if c.type in _NAMES), None)
            name = _split(_text(created, src))[0] if created is not None else ""
            typ = name if name[:1].isupper() else None
        elif right.type in _CALLS:
            typ = right
        add(left, node.end_byte, typ)

    params = scope.child_by_field_name("parameters")
    for param in params.named_children if params is not None else ():
        add(param.child_by_field_name("name"), scope.start_byte, _type(param.child_by_field_name("type"), src))

    def visit(node: Node) -> None:
        nonlocal names
        kind = node.type
        if kind in _ASSIGNMENTS:
            assign(node)
        elif kind == "anonymous_function" and names is None and (by_ref := _by_ref_uses(node, src)):
            inner = node.child_by_field_name("body")
            names = by_ref   # every write in the closure (assignment, foreach, catch) binds the outer name
            for write in _walk(inner, _STOP) if inner is not None else ():
                visit(write)
            names = None
        elif kind == "foreach_statement":   # written after the collection: `foreach ($r->all() as $r)` reads the old $r
            for child in node.named_children[1:]:
                if child.type == "variable_name":
                    add(child, child.end_byte, None)
                elif child.type in ("pair", "by_ref", "list_literal"):   # `$k => [$a, 'x' => [$b]]`: each untyped
                    for var in _walk(child, frozenset()):
                        add(var, child.end_byte, None)
        elif kind == "catch_clause":
            caught = node.child_by_field_name("type")
            types = caught.named_children if caught is not None else []
            add(node.child_by_field_name("name"), node.start_byte, _type(types[0], src) if len(types) == 1 else None)
        elif kind in ("global_declaration", "static_variable_declaration"):
            for var in (c for c in node.named_children if c.type == "variable_name"):
                add(var, node.start_byte, None)
            if kind == "static_variable_declaration":
                add(node.child_by_field_name("name"), node.start_byte, None)

    body = scope.child_by_field_name("body") if scope.type != "program" else scope
    for node in _walk(body, _STOP) if body is not None else ():
        visit(node)
    return out


def _lookup(node: Node, name: str, at: int, src: bytes, scopes: dict, depth: int = 0) -> str | None:
    """*name*'s type read at *at* inside *node*: one type its function's bindings before *at* agree on, else None."""
    scope = node.parent
    while scope is not None:
        if scope.type in _FUNCS:
            break
        if scope.type in _STOP:   # a class body: no function holds the call
            return None
        scope = scope.parent
    hits: set[str | None] = set()
    late = False
    while True:
        if scope is None:   # top-level code
            scope = node
            while scope.parent is not None:
                scope = scope.parent
        key = ("php", scope.start_byte, scope.end_byte)
        if key not in scopes:
            scopes[key] = _bindings(scope, src)
        hits |= {_resolved(typ, src, scopes, depth) for declared, typ in scopes[key].get(name, ())
                 if late or declared <= at}
        captured = scope.type == "anonymous_function" and name in {
            _text(v, src).lstrip("&").strip() for c in scope.named_children
            if c.type == "anonymous_function_use_clause" for v in c.named_children}
        if captured or (scope.type == "arrow_function" and not hits):
            # A closure's own writes may not run: the captured value stays possible. A `use (&$r)` reads the
            # value at the call, so every write of the outer function counts, later ones too.
            late = late or (captured and name in _by_ref_uses(scope, src))
            node, scope = scope, scope.parent
            while scope is not None and scope.type not in _FUNCS:
                scope = scope.parent
            continue
        return next(iter(hits)) if len(hits) == 1 else None


def _resolved(typ: object, src: bytes, scopes: dict, depth: int) -> str | None:
    if typ is None or isinstance(typ, str):
        return typ
    key = ("php", "mark", typ.start_byte, typ.end_byte, depth)   # each binding is typed once per depth, not per read
    if key not in scopes:
        scopes[key] = _call_mark(typ, src, scopes, depth)
    return scopes[key]


def _call_mark(value: Node, src: bytes, scopes: dict, depth: int) -> str | None:
    """A copy `$y` -> what `$y` is there; `$this->f()` / `self::f()` / `static::f()` -> `=this.f()`; `T::f()` and
    `$y->f()` (`$y` typed T) -> `=T.f()`; `f()` -> `=f()`. Anything else (`parent::`, a chain) is None."""
    if depth > 4:
        return None
    if value.type == "variable_name":
        name = _text(value, src)
        return None if name == "$this" else _lookup(value, name, value.start_byte, src, scopes, depth + 1)
    name = value.child_by_field_name("name") if value.type != "function_call_expression" else \
        value.child_by_field_name("function")
    if name is None or name.type not in _NAMES:
        return None
    called = _split(_text(name, src))[0]
    if value.type == "function_call_expression":   # `\Other\make()` is not this namespace's make: untyped
        return f"={called}()" if name.type != "qualified_name" else None
    if value.type == "scoped_call_expression":
        scope = value.child_by_field_name("scope")
        text = _text(scope, src) if scope is not None else ""
        if text in ("self", "static"):
            return f"=this.{called}()"
        owner = _split(text)[0] if scope is not None and scope.type in _NAMES else ""
        return f"={owner}.{called}()" if owner[:1].isupper() else None
    obj = value.child_by_field_name("object")
    if obj is not None and obj.type == "member_access_expression" \
            and (this := obj.child_by_field_name("object")) is not None and _text(this, src) == "$this":
        prop = obj.child_by_field_name("name")
        owner = _properties(value, src, scopes).get(_text(prop, src)) if prop is not None else None
        return f"={owner}.{called}()" if owner else None
    if obj is None or obj.type != "variable_name":
        return None
    if _text(obj, src) == "$this":
        return f"=this.{called}()"
    owner = _lookup(value, _text(obj, src), obj.start_byte, src, scopes, depth + 1)
    return f"={owner}.{called}()" if owner and not owner.startswith("=") else None


def _properties(node: Node, src: bytes, scopes: dict) -> dict[str, str | None]:
    """The typed properties (promoted constructor parameters too) of the class holding *node*, by name."""
    cls = node.parent
    while cls is not None and cls.type not in _CLASSES and cls.type != "anonymous_class":
        cls = cls.parent
    if cls is None:
        return {}
    key = ("php", "props", cls.start_byte)
    if key not in scopes:
        found: dict[str, str | None] = {}
        for prop in _walk(cls, _STOP - {"method_declaration"}):
            if prop.type == "property_declaration":
                for element in (c for c in prop.named_children if c.type == "property_element"):
                    var = element.child_by_field_name("name")
                    if var is not None:
                        found[_text(var, src).lstrip("$")] = _type(prop.child_by_field_name("type"), src)
            elif prop.type == "property_promotion_parameter" and (var := prop.child_by_field_name("name")) is not None:
                found[_text(var, src).lstrip("$")] = _type(prop.child_by_field_name("type"), src)
        scopes[key] = found
    return scopes[key]


def receiver_type(call: Node, src: bytes, scopes: dict, cfg: LanguageConfig, file_wide: str | None) -> str | None:
    """`$r->get()`: the bindings that reach the call. `$this`, `$this->x` and any other receiver keep the file-wide
    table's answer."""
    obj = call.child_by_field_name("object") if call.type in ("member_call_expression",
                                                              "nullsafe_member_call_expression") else None
    if obj is None or obj.type != "variable_name" or _text(obj, src) == "$this":
        return file_wide
    return _lookup(call, _text(obj, src), obj.start_byte, src, scopes)


def _returns(root: Node, src: bytes, table: dict[str, str], cfg: LanguageConfig) -> None:
    """`Owner.f()` (a method) or `f()` (a function) -> its declared return type; `self` is the class itself,
    `static` the class the call is made on (LATE_STATIC_RETURN). Two declarations that disagree give no entry."""
    from app.modules.parsers.code_parser.engine import _nodes_of_types

    found: dict[str, set[str | None]] = {}
    for function in _nodes_of_types(root, cfg, ("method_declaration", "function_definition")):
        name = function.child_by_field_name("name")
        owner = function.parent
        while owner is not None and owner.type not in _CLASSES and owner.type not in _FUNCS:
            owner = owner.parent
        owner_name = owner.child_by_field_name("name") if owner is not None and owner.type in _CLASSES else None
        if name is None or (function.type == "method_declaration") != (owner_name is not None):
            continue
        returns = function.child_by_field_name("return_type")
        written = _text(returns, src).lstrip("?").strip() if returns is not None else ""
        # `static` is the called class, resolved by the builder against the call's owner; `self` is this one
        typ = LATE_STATIC_RETURN if owner_name is not None and written == "static" else \
            _text(owner_name, src) if owner_name is not None and written == "self" else _type(returns, src)
        key = f"{_text(owner_name, src)}.{_text(name, src)}()" if owner_name is not None else f"{_text(name, src)}()"
        found.setdefault(key, set()).add(typ)
    for key, types in found.items():
        if len(types) == 1 and None not in types:
            table.setdefault(key, next(iter(types)))
        elif len(types) > 1:
            table.setdefault(key, AMBIGUOUS_RETURN)
