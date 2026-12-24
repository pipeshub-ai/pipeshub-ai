"""Kotlin heritage: `class A : Base(), Iface` gives INHERITS Base (a constructor call names a class) and
IMPLEMENTS Iface; an interface's supertypes are INHERITS (the builder's convention for an interface extending one);
`Iface by impl` is IMPLEMENTS. A supertype is matched by name: Kotlin imports are not read yet.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.parsers.code_parser.models import PendingEdgeFact, Relation

if TYPE_CHECKING:
    from tree_sitter import Node

__all__ = ["heritage"]


def _type_name(user_type: Node, src: bytes) -> tuple[str, str | None]:
    """`k.Base<Int>` -> ("Base", "k"): type arguments are not part of the name."""
    parts = [src[c.start_byte:c.end_byte].decode("utf-8", "replace") for c in user_type.named_children
             if c.type == "identifier"]
    return parts[-1], ".".join(parts[:-1]) or None


def heritage(node: Node, src: bytes, out: list[PendingEdgeFact], idx: int) -> None:
    interface = any(c.type == "interface" for c in node.children)
    for specs in (c for c in node.named_children if c.type == "delegation_specifiers"):
        for spec in (s for s in specs.named_children if s.type == "delegation_specifier"):
            head = spec.named_children[0] if spec.named_children else None
            if head is None:
                continue
            # `Base()` is constructor_invocation > user_type; `Iface by impl` is explicit_delegation > user_type.
            user_type = head if head.type == "user_type" else next(
                (c for c in head.named_children if c.type == "user_type"), None)
            if user_type is None:
                continue
            name, prefix = _type_name(user_type, src)
            inherits = interface or head.type == "constructor_invocation"
            out.append(PendingEdgeFact(relation=Relation.INHERITS if inherits else Relation.IMPLEMENTS,
                                       to_name=name, line=spec.start_point[0] + 1, from_symbol=idx,
                                       qualified_prefix=prefix))
