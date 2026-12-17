"""A generic write that sets a record's ``recordGroupId`` gives the group its ``repoKey``, as every record writer does (``ensure_nodes`` and the
conditional writers take a collection and a field map, so no one of them knows it is writing a code record into a group).

``stamp_generic_record_group_writes(cls)`` wraps those writers of a provider class: after a write to the ``records`` collection whose payload names a
``recordGroupId``, it calls ``_stamp_record_group_keys(keys, group_ids, transaction)`` on the provider. A provider that does not implement it raises, so
a write that would go unstamped is an error in tests and in production alike, never a silent miss.
"""
from __future__ import annotations

import functools
import inspect
from typing import Any

GENERIC_RECORD_WRITERS = (
    "ensure_nodes", "create_node_if_absent", "update_node_if_match", "update_node_if_unchanged", "update_node_fields_if",
    "update_node_fields_if_match", "update_nodes_fields_if_match", "compare_and_set_record_fields",
)
_RECORDS = "records"


def _written(arguments: dict[str, Any], result: object) -> tuple[list[str], list[str]]:
    """(record keys, group ids) this call wrote: the keys the write applied to, and the groups its payload names."""
    if arguments.get("collection", _RECORDS) != _RECORDS:
        return [], []
    key = arguments.get("key")
    payloads: list[tuple[str | None, dict[str, Any]]] = [(key, arguments[n]) for n in ("node", "updates", "fields") if isinstance(arguments.get(n), dict)]
    payloads.extend((node.get("id") or node.get("_key"), node) for node in arguments.get("nodes") or [] if isinstance(node, dict))
    payloads.extend((row[0], row[1]) for row in arguments.get("rows") or [])
    payloads.extend((record_id, arguments.get("fields") or {}) for record_id in arguments.get("record_ids") or [])
    named = [(k, p["recordGroupId"]) for k, p in payloads if p.get("recordGroupId")]
    if not named or result is False:
        return [], []
    applied = set(result) if isinstance(result, list) else None          # the keys a batch writer reports it applied
    keys = sorted({k for k, _ in named if k and (applied is None or k in applied)})
    groups = sorted({g for k, g in named if applied is None or k in applied})
    return keys, groups


def stamp_generic_record_group_writes(cls: type) -> None:
    for name in GENERIC_RECORD_WRITERS:
        fn = cls.__dict__.get(name)
        if fn is None or not inspect.iscoroutinefunction(fn) or getattr(fn, "_stamps_record_groups", False):
            continue

        def make(fn: Any = fn) -> Any:  # noqa: ANN401
            signature = inspect.signature(fn)

            @functools.wraps(fn)
            async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                result = await fn(self, *args, **kwargs)
                bound = signature.bind(self, *args, **kwargs)
                bound.apply_defaults()
                keys, groups = _written(dict(bound.arguments), result)
                if groups:
                    await self._stamp_record_group_keys(keys, groups, bound.arguments.get("transaction"))
                return result
            wrapper._stamps_record_groups = True
            return wrapper
        setattr(cls, name, make())
