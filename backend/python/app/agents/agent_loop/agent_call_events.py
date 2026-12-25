"""What one request's model calls announce (``app.platform_events``), for whichever plug-in listens.

``UsageReportingTransport`` emits ``agent.model_call.started`` as a call is sent and ``agent.model_call.finished`` with
the cache counts its provider reported. Ids, enums and counts only: never a prompt, a tool schema or a key.

A tool list travels as ``tool_list_id``, a number this process gives each distinct list of a request. A listener that
needs the list reads it with ``sent_tools`` during the emit, while the request still holds it, and digests it off the
call's path: hashing the schemas inline would cost a large tool list milliseconds on every call. With no listener no
id is given and nothing is emitted.

These are not ``llm.call.completed`` (``app.utils.model_call_events``), which a LangChain callback fires for each
model the factory builds: an agent's calls through the provider's own SDK fire no callback, and that event knows no
route, conversation or tool list.
"""

from __future__ import annotations

import hashlib
import itertools
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harness_core.kernel.core.tool_schema import ToolSchema

# A request keeps its last few lists: a mode change or a lazily grown list adds one.
MAX_TOOL_LISTS_PER_REQUEST = 16

_IDS = itertools.count(1)


class SentToolList:
    __slots__ = ("__weakref__", "id", "tools")

    def __init__(self, list_id: int, tools: tuple[ToolSchema, ...]) -> None:
        self.id = list_id
        self.tools = tools


# Held weakly: a list lives as long as the request that sent it, never longer because a listener once asked for it.
_LIVE: weakref.WeakValueDictionary[int, SentToolList] = weakref.WeakValueDictionary()


def sent_tools(tool_list_id: int | None) -> tuple[ToolSchema, ...] | None:
    """The tool list ``tool_list_id`` names, while the request that sent it is alive; None once it is gone."""
    found = None if tool_list_id is None else _LIVE.get(tool_list_id)
    return None if found is None else found.tools


class ToolListIds:
    """One request's tool lists, each under one id, shared by every transport of the request, so a list sent call
    after call keeps its id and a listener digests it once."""

    def __init__(self, max_lists: int = MAX_TOOL_LISTS_PER_REQUEST) -> None:
        self._max_lists = max_lists
        self._lists: OrderedDict[tuple[object, ...], SentToolList] = OrderedDict()

    @staticmethod
    def _key(tools: Sequence[ToolSchema]) -> tuple[object, ...]:
        """Each tool's name and description, and each key of its schema with the identity of its value. Every turn
        builds its schemas afresh from the same tools, whose parts are the same objects, and a list kept here holds
        them, so an id cannot be reused while its entry lives. Same names with another schema are another list.
        Serialising the schemas here would cost the call milliseconds."""
        return tuple(
            (tool.name, tool.description, tuple((k, id(v)) for k, v in tool.input_schema.items())) for tool in tools
        )

    def of(self, tools: Sequence[ToolSchema] | None) -> int | None:
        if not tools:
            return None
        key = self._key(tools)
        found = self._lists.get(key)
        if found is None:
            found = self._lists[key] = SentToolList(next(_IDS), tuple(tools))
            _LIVE[found.id] = found
            while len(self._lists) > self._max_lists:
                self._lists.popitem(last=False)
        return found.id


def principal_key(org_id: str | None, cache_principal: str | None) -> str | None:
    """Whose prompt cache a request's calls may share (``cache_principal``: the person a run is for, a service
    account, or the person a service caller names), as an opaque key: equal for one principal, and never the identity
    itself, which may be an email address."""
    if not cache_principal:
        return None
    return hashlib.sha256(f"{org_id or ''}\0{cache_principal}".encode()).hexdigest()[:32]


@dataclass(eq=False)
class ModelCallRequest:
    """One request's facts for its model-call events, shared by every transport the request builds, whichever
    registration (LangChain or the provider's SDK) serves a call. None of it is logged.

    ``principal_key``: ``principal_key()`` of the request's cache principal, never its ``user_id``: a service agent
    runs as one shared identity for every caller.
    ``opening``: the conversation had no turn before this request. The request's first main call clears it, so no
    later call of the request is announced as a new conversation's.
    ``tool_lists``: each list's id, so a listener digests it once per request."""

    conversation_id: str | None = None
    principal_key: str | None = None
    opening: bool = False
    tool_lists: ToolListIds = field(default_factory=ToolListIds)


__all__ = [
    "MAX_TOOL_LISTS_PER_REQUEST",
    "ModelCallRequest",
    "SentToolList",
    "ToolListIds",
    "principal_key",
    "sent_tools",
]
