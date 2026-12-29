"""Ruby heritage and calls.

Heritage: `class A < Base` and `class A < Mod::Base` are INHERITS; `include M` and `extend M` directly in a class or
module body are IMPLEMENTS (an `extend` fact carries context "extend": M's methods are singleton methods, so no
instance method overrides them). A superclass that is an expression (`class A < Struct.new(:a)`) names no class and
gives nothing; `prepend M` gives nothing, as its methods wrap the class's rather than being overridden by them.

Calls: Ruby cannot tell a local variable from a self-call by syntax, so a bare `validate` is a call unless its
method (else the file's top level) binds the name. `User.new` and `Admin::User.new` call the class; a bare `new`
or `self.new` calls the enclosing class. A mixin line is heritage, never a call.

Receivers: a local assigned `X.new` in a method, and an `@ivar` assigned `X.new` in the file, are typed by the
written constant; the builder looks constants up lexically (`edge_builder._ruby_constant`).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.parsers.code_parser.models import (
    SINGLETON_MIXIN,
    STATIC,
    PendingEdgeFact,
    Relation,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from app.modules.parsers.code_parser.lang_config import LanguageConfig

__all__ = ["callee", "heritage", "modifiers", "type_table"]

_NAMES = frozenset({"constant", "scope_resolution"})
_MIXINS = frozenset({"include", "extend"})
_NOT_CALLS = _MIXINS | {"prepend"}
_SCOPES = frozenset({"method", "singleton_method", "program"})
# Nodes whose identifiers are all bound names: parameters, assignment targets, rescue and pattern variables.
_BINDERS = frozenset({"left_assignment_list", "destructured_left_assignment", "exception_variable"})
_PATTERN_OWNERS = frozenset({"in_clause", "match_pattern", "test_pattern"})
# A parent in which an identifier is a definition's name or a binding, never a call of its own. A hash `pair` is not
# one: both `{k => v}` sides are evaluated, and `{key: helper}` writes its key as a hash_key_symbol.
_NOT_CALL_PARENTS = frozenset({"method", "singleton_method", "alias", "undef"}) | _BINDERS


def _text(node: Node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _split(node: Node, src: bytes) -> tuple[str, str | None]:
    """`A::B::C` -> ("C", "A.B"), dotted as the builder reads qualifiers; `::Top` is the top-level Top."""
    prefix, _, name = _text(node, src).lstrip(":").rpartition("::")
    return name, prefix.replace("::", ".") or None


def _receiverless(node: Node, src: bytes, names: frozenset[str]) -> bool:
    method = node.child_by_field_name("method")
    return (node.type == "call" and node.child_by_field_name("receiver") is None and method is not None
            and _text(method, src) in names)


def heritage(node: Node, src: bytes, out: list[PendingEdgeFact], idx: int) -> None:
    superclass = node.child_by_field_name("superclass") if node.type == "class" else None
    for item in superclass.named_children if superclass is not None else ():
        if item.type in _NAMES:
            name, prefix = _split(item, src)
            out.append(PendingEdgeFact(relation=Relation.INHERITS, to_name=name, line=node.start_point[0] + 1,
                                       from_symbol=idx, qualified_prefix=prefix))
    body = node.child_by_field_name("body")
    for stmt in body.named_children if body is not None else ():
        if not _receiverless(stmt, src, _MIXINS):
            continue
        context = SINGLETON_MIXIN if _text(stmt.child_by_field_name("method"), src) == "extend" else None
        args = stmt.child_by_field_name("arguments")
        for arg in args.named_children if args is not None else ():
            if arg.type in _NAMES:
                name, prefix = _split(arg, src)
                out.append(PendingEdgeFact(relation=Relation.IMPLEMENTS, to_name=name, line=stmt.start_point[0] + 1,
                                           from_symbol=idx, qualified_prefix=prefix, context=context))


def modifiers(node: Node, _src: bytes) -> tuple[str, ...]:
    """STATIC for a singleton method (`def self.x`, or a `def` inside `class << self`): the builder's mixin lookup
    reads it, as an `include`d module's singleton methods are not the class's and an `extend`ed one's instance
    methods are its singleton methods."""
    if node.type == "singleton_method":
        return (STATIC,)
    if node.type != "method":
        return ()
    up = node.parent
    while up is not None and up.type not in ("class", "module", "singleton_class", "method", "singleton_method"):
        up = up.parent
    return (STATIC,) if up is not None and up.type == "singleton_class" else ()


def _identifiers(node: Node) -> list[Node]:
    out, stack = [], [node]
    while stack:
        n = stack.pop()
        if n.type == "identifier":
            out.append(n)
        stack.extend(n.named_children)
    return out


def _parameter_names(n: Node) -> list[Node]:
    """The names a parameter list or parameter binds: `x` of `x = helper()`, never its default's identifiers."""
    if n.type == "identifier":
        return [n]
    if n.type == "destructured_parameter" or n.type.endswith("parameters"):
        return [i for c in n.named_children for i in _parameter_names(c)]
    name = n.child_by_field_name("name")
    return [name] if name is not None and name.type == "identifier" else []


def _binder_names(n: Node, src: bytes) -> list[str] | None:
    """The names *n* binds when it is a parameter list or parameter, a multiple-assignment target, `rescue => e`, or
    a `for` / pattern-matching clause (its pattern only); None for any other node."""
    t = n.type
    if t.endswith(("parameters", "_parameter")):
        return [_text(i, src) for i in _parameter_names(n)]
    if t in _BINDERS:
        return [_text(i, src) for i in _identifiers(n)]
    if t != "for" and t not in _PATTERN_OWNERS:
        return None
    pattern = n.child_by_field_name("pattern")
    if pattern is None:
        return []
    # `in {name:}` binds `name`; `in {age: Integer => g}` binds only `g` (an identifier).
    return [*(_text(i, src) for i in _identifiers(pattern)),
            *(_text(key, src).rstrip(":") for p in _walk(pattern) if p.type == "keyword_pattern"
              and p.child_by_field_name("value") is None and (key := p.child_by_field_name("key")) is not None)]


def _bound(scope: Node, src: bytes) -> frozenset[str]:
    """Every name *scope* binds anywhere in it. Over-approximates Ruby's scopes (a name bound in one block is a
    local everywhere in the method): that loses a call, never adds a false one."""
    names: set[str] = set()
    stack = [scope]
    while stack:
        n = stack.pop()
        bound = _binder_names(n, src)
        if bound is not None:
            names.update(bound)
        elif n.type in ("assignment", "operator_assignment"):
            left = n.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                names.add(_text(left, src))
        stack.extend(n.named_children)
    return frozenset(names)


def _walk(node: Node) -> list[Node]:
    out, stack = [], [node]
    while stack:
        n = stack.pop()
        out.append(n)
        stack.extend(n.named_children)
    return out


# One file's bound names per scope, held with the source they were read from (compared by identity, so a reused
# id() never serves another file's names). Replaced as a whole, so a parse in another thread never sees it half-built.
# A one-slot list, so the entry is swapped without a `global` rebinding.
_bound_cache: list[tuple[bytes, dict[tuple[int, int], frozenset[str]]] | None] = [None]


def _bound_in(scope: Node, src: bytes) -> frozenset[str]:
    entry = _bound_cache[0]
    if entry is None or entry[0] is not src:
        entry = _bound_cache[0] = (src, {})
    key = (scope.start_byte, scope.end_byte)
    found = entry[1].get(key)
    if found is None:
        found = entry[1][key] = _bound(scope, src)
    return found


def _is_bare_call(node: Node, src: bytes) -> bool:
    parent = node.parent
    if parent is None or parent.type in _NOT_CALL_PARENTS or parent.type.endswith("parameters"):
        return False
    if parent.type.endswith("_parameter") and node != parent.child_by_field_name("value"):
        return False   # the parameter's name; its default (`y: other`) is evaluated
    if parent.type in ("call", "scope_resolution") and node != parent.child_by_field_name("receiver"):
        return False
    if parent.type in ("assignment", "operator_assignment") and node == parent.child_by_field_name("left"):
        return False
    scope = parent
    while scope.type not in _SCOPES and scope.parent is not None:
        scope = scope.parent
    return _text(node, src) not in _bound_in(scope, src)


def _own_class(node: Node, src: bytes) -> tuple[str | None, str | None]:
    cur = node.parent
    while cur is not None and cur.type != "class":
        cur = cur.parent
    name = cur.child_by_field_name("name") if cur is not None else None
    return _split(name, src) if name is not None else (None, None)


def callee(node: Node, src: bytes, _cfg: LanguageConfig) -> tuple[str | None, bool, str | None, str | None]:
    """(name, is_member, receiver, qualifier) of a `call` node or a bare identifier that is a call."""
    if node.type == "identifier":
        if not _is_bare_call(node, src):
            return None, False, None, None
        name = _text(node, src)
        if name == "new":
            cls, prefix = _own_class(node, src)
            return (cls, False, None, prefix) if cls else (None, False, None, None)
        return name, False, None, None
    method = node.child_by_field_name("method")
    if method is None or _receiverless(node, src, _NOT_CALLS):
        return None, False, None, None
    name = _text(method, src)
    receiver = node.child_by_field_name("receiver")
    if name == "new":
        if receiver is not None and receiver.type in _NAMES:
            cls, prefix = _split(receiver, src)
            if _text(receiver, src).startswith("::"):
                prefix = f"::{prefix or ''}"   # `::Top.new` is the top-level Top, which the builder's lookup reads
            return cls, False, None, prefix
        if receiver is None or receiver.type == "self":
            cls, prefix = _own_class(node, src)
            if cls:
                return cls, False, None, prefix
    if receiver is None:
        return name, False, None, None
    qualifier = _text(receiver, src)
    return name, True, qualifier.rsplit(".", 1)[-1], qualifier


_METHOD_SCOPES = ("method", "singleton_method")


def _constructed(value: Node | None, src: bytes) -> str | None:
    """`Admin::User.new(..)` -> `Admin::User`: the written path, which the builder looks up as a constant."""
    if value is None or value.type != "call":
        return None
    method, receiver = value.child_by_field_name("method"), value.child_by_field_name("receiver")
    return _text(receiver, src) if method is not None and _text(method, src) == "new" and receiver is not None \
        and receiver.type in _NAMES else None


def type_table(root: Node, src: bytes, table: dict[str, str], _cfg: LanguageConfig) -> None:
    """With a method as *root* (the engine reads a method's own table first): its locals assigned `Const.new`. With
    the file: `@ivars` assigned `Const.new` (or `||= Const.new`) anywhere in it. A name assigned anything else in the
    scope, or two classes, or bound as a parameter, block parameter, `for` or pattern variable, multiple-assignment
    target or `rescue => e`, is dropped."""
    local = root.type in _METHOD_SCOPES
    seen: dict[str, set[str | None]] = {}
    stack = list(root.named_children)
    while stack:
        node = stack.pop()
        if not (local and node.type in (*_METHOD_SCOPES, "class", "module", "singleton_class")):
            stack.extend(node.named_children)   # a nested def's locals are its own; ivars count file-wide
        bound = _binder_names(node, src) if local else None
        for name in bound or ():
            seen.setdefault(name, set()).add(None)
        if bound is not None or node.type not in ("assignment", "operator_assignment"):
            continue
        left = node.child_by_field_name("left")
        if left is None or left.type not in (("identifier", "instance_variable") if local else ("instance_variable",)):
            continue
        typed = node.type == "assignment" or _text(node.child_by_field_name("operator"), src) == "||="
        seen.setdefault(_text(left, src), set()).add(_constructed(node.child_by_field_name("right"), src) if typed
                                                     else None)
    for key, types in seen.items():
        if len(types) == 1 and None not in types:
            table.setdefault(key, next(iter(types)))
