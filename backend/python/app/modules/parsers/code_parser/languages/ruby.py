"""Ruby heritage: `class A < Base` and `class A < Mod::Base` are INHERITS.

A superclass that is an expression (`class A < Struct.new(:a)`) names no class and gives nothing. Mixins
(`include M`, also inside a `module`) stay CALLS facts until the engine reads heritage for modules.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.parsers.code_parser.models import PendingEdgeFact, Relation

if TYPE_CHECKING:
    from tree_sitter import Node

__all__ = ["heritage"]

_NAMES = frozenset({"constant", "scope_resolution"})


def heritage(node: Node, src: bytes, out: list[PendingEdgeFact], idx: int) -> None:
    superclass = node.child_by_field_name("superclass")
    for item in superclass.named_children if superclass is not None else ():
        if item.type in _NAMES:
            # `::Top` is the top-level Top; `A::B::C` is C qualified by `A.B`, dotted as the builder reads qualifiers.
            prefix, _, name = src[item.start_byte:item.end_byte].decode("utf-8", "replace").lstrip(":").rpartition("::")
            out.append(PendingEdgeFact(relation=Relation.INHERITS, to_name=name, line=node.start_point[0] + 1,
                                       from_symbol=idx, qualified_prefix=prefix.replace("::", ".") or None))
