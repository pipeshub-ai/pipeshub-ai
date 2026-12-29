"""Kotlin heritage: `class A : Base(), Iface` gives INHERITS Base (a constructor call names a class) and
IMPLEMENTS Iface; an interface's supertypes are INHERITS (the builder's convention for an interface extending one);
`Iface by impl` is IMPLEMENTS. A class with no primary constructor whose secondary constructor calls `super(...)`
names its superclass bare (`class V : View { constructor(c: Int) : super(c) }`): its one bare supertype is INHERITS.
A supertype is matched by name: Kotlin imports are not read yet.

Receivers: the type table reads written types (`b: Box`, `val b: Box?`) and `val b = Box()`; the builder's JVM
package scope stands in for imports. Two grammar quirks are undone here: a prefix operator read into the callee
(`!ok()`), and a delegating class's body read as a trailing lambda (`: R by d { ... }`).
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from app.modules.parsers.code_parser.models import PendingEdgeFact, Relation

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tree_sitter import Node

    from app.modules.parsers.code_parser.lang_config import LanguageConfig

__all__ = ["body", "callee", "heritage", "type_table"]


def _type_name(user_type: Node, src: bytes) -> tuple[str, str | None]:
    """`k.Base<Int>` -> ("Base", "k"): type arguments are not part of the name."""
    parts = [src[c.start_byte:c.end_byte].decode("utf-8", "replace") for c in user_type.named_children
             if c.type == "identifier"]
    return parts[-1], ".".join(parts[:-1]) or None


def _super_called_bare(node: Node, specs: list[Node]) -> bool:
    """Whether the class's superclass is its one bare supertype: no primary constructor, no `Base()` supertype, and a
    secondary constructor delegating to `super(...)`. Two or more bare supertypes stay IMPLEMENTS (which is the class
    needs the supertypes' kinds)."""
    if any(c.type == "primary_constructor" for c in node.named_children):
        return False
    heads = [s.named_children[0].type for s in specs if s.named_children]
    if heads.count("user_type") != 1 or "constructor_invocation" in heads:
        return False
    own = next((c for c in node.named_children if c.type == "class_body"), None) or body(node)
    return any(d.type == "constructor_delegation_call" and d.children and d.children[0].type == "super"
               for c in (own.named_children if own is not None else ()) if c.type == "secondary_constructor"
               for d in c.named_children)


def heritage(node: Node, src: bytes, out: list[PendingEdgeFact], idx: int) -> None:
    interface = any(c.type == "interface" for c in node.children)
    for specs in (c for c in node.named_children if c.type == "delegation_specifiers"):
        specs_list = [s for s in specs.named_children if s.type == "delegation_specifier"]
        bare_super = not interface and _super_called_bare(node, specs_list)
        for spec in specs_list:
            head = spec.named_children[0] if spec.named_children else None
            if head is None:
                continue
            # `Base()` is constructor_invocation > user_type; `Iface by impl` is explicit_delegation > user_type.
            user_type = head if head.type == "user_type" else next(
                (c for c in head.named_children if c.type == "user_type"), None)
            if user_type is None:
                continue
            name, prefix = _type_name(user_type, src)
            inherits = interface or head.type == "constructor_invocation" or (bare_super and head.type == "user_type")
            out.append(PendingEdgeFact(relation=Relation.INHERITS if inherits else Relation.IMPLEMENTS,
                                       to_name=name, line=spec.start_point[0] + 1, from_symbol=idx,
                                       qualified_prefix=prefix))



# Type-table key prefix of an explicitly imported name; its value is the imported type's full path (`com.acme.Other`
# for `import com.acme.Other as Config`). The space keeps it apart from every variable name.
IMPORTED = "import "
# Type-table key prefix of a type name written qualified (`AlertDialog.Builder`), Java's table too; its value is the
# qualifier, or "" when the file writes the name several ways (jvm.package_types).
QUALIFIED = "qualified "
# `!ok()`, `-count(x)`, `+x()`: a prefix operator the grammar keeps inside the callee.
_PREFIX_OPERATORS = re.compile(r"^[!+\-]+\s*")
# `n?.parse()`, `b!!.ok()`: the safe-call and not-null marks are no part of the receiver's name.
_NULL_MARKS = re.compile(r"(\?|!!)(?=\.|$)")


def callee(node: Node, src: bytes, cfg: LanguageConfig) -> tuple[str | None, bool, str | None, str | None]:
    """The engine's callee without the operators the grammar reads into it: tree-sitter-kotlin parses `!ok()` as a
    call of `!ok` and `!b.ok()` as a call on `!b`, so neither callee nor receiver was ever resolved."""
    # Imported here: the engine imports this module.
    from app.modules.parsers.code_parser.engine import _generic_callee

    name, member, receiver, qualifier = _generic_callee(node, src, cfg)
    if not qualifier:
        return name, member, receiver, qualifier
    stripped = _NULL_MARKS.sub("", _PREFIX_OPERATORS.sub("", qualifier))
    if stripped == qualifier:
        return name, member, receiver, qualifier
    if not stripped:
        return name, False, None, None
    return name, True, stripped.rsplit(".", 1)[-1], stripped


def body(node: Node) -> Node | None:
    """The body of `class C(d: R) : R by d { ... }` (or such an `object`) when the grammar reads
    `d { ... }` as a call with a trailing lambda (it does depending on the body's contents), leaving the class no
    `class_body`: that lambda (then always the class's last child)."""
    if node.type not in ("class_declaration", "object_declaration"):
        return None
    specs = next((c for c in node.named_children if c.type == "delegation_specifiers"), None)
    last = specs.named_children[-1] if specs is not None and specs.named_children else None
    deleg = next((c for c in last.named_children if c.type == "explicit_delegation"), None) if last is not None else None
    call = deleg.named_children[-1] if deleg is not None and deleg.named_children else None
    lam = call.named_children[-1] if call is not None and call.type == "call_expression" and call.named_children else None
    found = lam.named_children[0] if lam is not None and lam.type == "annotated_lambda" and lam.named_children else None
    return found if found is not None and found.type == "lambda_literal" else None


def _declared_type(node: Node | None, src: bytes) -> str | None:
    """`Box`, `Box?` -> `Box`, `Outer.Inner<T>` -> `Outer.Inner` (type arguments dropped); None for any other type,
    and for a package-qualified `com.acme.other.Box`: the table holds bare names, which the package scope would read
    as the caller's own package's `Box`."""
    if node is not None and node.type == "nullable_type":
        node = next((c for c in node.named_children if c.type == "user_type"), None)
    if node is None or node.type != "user_type":
        return None
    name, qualifier = _type_name(node, src)
    if not name[:1].isupper() or (qualifier and qualifier[:1].islower()):
        return None
    return f"{qualifier}.{name}" if qualifier else name


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        cur = stack.pop()
        yield cur
        stack.extend(cur.named_children)


def _scope_walk(root: Node) -> Iterator[Node]:
    """*root* and its descendants, without a nested function or `catch` block: those are scopes of their own
    (FUNCTION_SCOPES), so their names never type the enclosing one."""
    stack = [root]
    while stack:
        cur = stack.pop()
        yield cur
        stack.extend(c for c in cur.named_children if c.type not in ("function_declaration", "catch_block"))


def _child(node: Node, *types: str) -> Node | None:
    return next((c for c in node.named_children if c.type in types), None)


def _binding(node: Node, src: bytes) -> tuple[Node | None, str | None]:
    """(name, type) when *node* binds a name: a parameter or property with a written type, a property initialized by
    an uppercase call (`val b = Box()`, a constructor by convention); a lambda parameter, `for` variable,
    destructuring entry or `catch` parameter binds an untyped name, which shadows a typed one."""
    if node.type in ("parameter", "class_parameter"):
        return _child(node, "identifier"), _declared_type(_child(node, "user_type", "nullable_type"), src)
    if node.type == "property_declaration":
        var = _child(node, "variable_declaration")
        if var is None:
            return None, None
        typ = _declared_type(_child(var, "user_type", "nullable_type"), src)
        value = _child(node, "call_expression") if typ is None else None
        head = value.named_children[0] if value is not None and value.named_children else None
        if head is not None and head.type == "identifier":
            text = src[head.start_byte:head.end_byte].decode("utf-8", "replace")
            typ = text if text[:1].isupper() else None
        return _child(var, "identifier"), typ
    if node.type == "variable_declaration" and node.parent is not None and node.parent.type != "property_declaration":
        return _child(node, "identifier"), None
    if node.type == "catch_block":
        return _child(node, "identifier"), None
    return None, None


def type_table(root: Node, src: bytes, table: dict[str, str], _cfg: LanguageConfig) -> None:
    """Names typed in *root* (the file, or one function: the engine reads a function's own table first). A name bound
    twice to different types, or once untyped, is dropped (Go's rule): a lambda parameter `b` never takes a
    property `b`'s type. A `catch` block is a scope of its own (FUNCTION_SCOPES): its caught name hides a typed
    one there only ("" types nothing), as do names it binds itself, and its enclosing scope's (the nearest `catch`
    block or function) other names keep their types in it. A function's table leaves out its nested functions and
    `catch` blocks, which have their own."""
    seen: dict[str, set[str | None]] = {}
    if root.type == "catch_block":
        outer = root.parent
        while outer is not None and outer.type not in ("function_declaration", "catch_block"):
            outer = outer.parent
        if outer is not None:
            type_table(outer, src, table, _cfg)
        for node in _scope_walk(root):   # the caught name, then the block's own: they hide the enclosing scope's
            name, typ = _binding(node, src)
            if name is not None:
                seen.setdefault(src[name.start_byte:name.end_byte].decode("utf-8", "replace"), set()).add(typ)
        for key, types in seen.items():
            table[key] = next(iter(types)).rpartition(".")[2] if len(types) == 1 and None not in types else ""
        return
    for node in root.named_children if root.type == "source_file" else ():
        path = _child(node, "qualified_identifier") if node.type == "import" else None
        parts = [src[c.start_byte:c.end_byte].decode("utf-8", "replace") for c in path.named_children] if path else []
        alias = _child(node, "identifier")
        if len(parts) > 1 and not src[node.start_byte:node.end_byte].rstrip().endswith(b"*"):
            # `import org.lib.Config` beats a same-package Config (jvm.package_types); a star import does not.
            name = src[alias.start_byte:alias.end_byte].decode("utf-8", "replace") if alias is not None else parts[-1]
            table[f"{IMPORTED}{name}"] = ".".join(parts)
    # The file's table reads every scope, so a name bound differently anywhere is dropped there.
    for node in _walk(root) if root.type == "source_file" else _scope_walk(root):
        name, typ = _binding(node, src)
        if name is not None:
            seen.setdefault(src[name.start_byte:name.end_byte].decode("utf-8", "replace"), set()).add(typ)
    written: dict[str, set[str]] = {}
    for key, types in seen.items():
        if len(types) == 1 and None not in types:
            qualifier, _, name = next(iter(types)).rpartition(".")
            table.setdefault(key, name)
            written.setdefault(name, set()).add(qualifier)
    for name, qualifiers in written.items():
        if qualifiers != {""}:   # one qualifier, else "" (written several ways): the package scope gives up
            table[f"{QUALIFIED}{name}"] = qualifiers.pop() if len(qualifiers) == 1 else ""
