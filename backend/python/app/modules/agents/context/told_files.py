"""The chat's files a turn's model calls are told about, decided once per turn.

A file the model is told about (the artifact reminder, `artifacts.list_artifacts`) is a parent of its answer, so a
file some member of the chat cannot open hides the answer from them. In a run others read
(`AgentContext.read_by_others`), the model is told about the files every member of the chat may open, as the file gate
judges them for the chat's weakest member, and about the files the request picked (`filters.records` and
`filters.recordsExact`), as its asker may open them. A run nobody else reads is told about every file its asker may
open. It is the rule of the sources a prompt names (`named_sources`), for the chat's own files.

A run whose knowledge is read as a service agent's own identity is told of no file that identity can't open the sources
of, picked or not: what it says is judged by what the agent can open.

A turn that is given none of the chat's earlier turns is told of none of their files either: only what its own run made,
and what the request picked.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.utils.record_access import knowledge_user_id_of, read_as_agent

if TYPE_CHECKING:
    from app.agents.agent_loop.context import AgentContext
    from app.services.artifact_registry.models import Actor

#: The ids of the records the turn's request picked (`picked_file_ids`); None when it picked none.
PICKED_FILES_KEY = "picked_file_ids"
#: The turn's `ToldFiles`, written by its context once worked out.
TOLD_FILES_KEY = "told_files"
#: Set when the turn is given none of the chat's earlier turns, though the chat has some.
THIS_RUN_FILES_KEY = "this_run_files_only"

# The keys of a request's filters that pick records themselves, rather than a source to search.
_RECORD_PICKS = ("records", "recordsExact")


@dataclass(frozen=True)
class ToldFiles:
    """Which of the chat's files the turn's model calls are told about.

    ``every_member_only``: only those every member of the chat may open, and the ``picked`` ones. Unset, every file the
    asker may open. ``read_as``: the service agent the run reads as, which must be able to open what the file was made
    from as well; None when it reads as its asker. ``this_run_only``: of the files not ``picked``, only those the run
    made. ``run_ids``: for the last two, what the run's own files name it by (their ``run_id``).
    """

    every_member_only: bool = False
    picked: frozenset[str] = field(default_factory=frozenset)
    read_as: Actor | None = None
    this_run_only: bool = False
    run_ids: frozenset[str] = field(default_factory=frozenset)


def picked_file_ids(requested: object) -> list[str] | None:
    """The records a request picked by id (`filters.records`, `filters.recordsExact`); None when it picked none. Taken
    from the client: a pick widens nothing, since a picked file is listed only as its asker may open it."""
    if not isinstance(requested, Mapping):
        return None
    ids = [
        value.strip()
        for key in _RECORD_PICKS
        for value in (requested.get(key) or [])
        if isinstance(value, str) and value.strip()
    ]
    return list(dict.fromkeys(ids)) or None


def told_files_for(context: AgentContext) -> ToldFiles:
    """Works out which files the turn's model is told about. `AgentContext.told_files` calls it once per turn and keeps
    the answer; read that, not this."""
    from app.services.artifact_registry.models import Actor

    state = context.tool_state
    read_as = Actor(org_id=context.org_id, user_id=knowledge_user_id_of(state)) if read_as_agent(state) else None
    # Never the conversation, which names its earlier runs' files too.
    own = {state.get("harness_run_id"), context.durable_run_id, context.run_id} - {context.conversation_id}
    this_run_only = bool(state.get(THIS_RUN_FILES_KEY))
    run_ids = (
        frozenset(str(run_id) for run_id in own if run_id) if read_as is not None or this_run_only else frozenset[str]()
    )
    if not context.read_by_others and not this_run_only:
        return ToldFiles(read_as=read_as, run_ids=run_ids)
    picked = context.tool_state.get(PICKED_FILES_KEY)
    return ToldFiles(
        every_member_only=context.read_by_others,
        picked=frozenset(p for p in (picked or []) if isinstance(p, str)),
        read_as=read_as,
        this_run_only=this_run_only,
        run_ids=run_ids,
    )


def told_files_in(state: Mapping[str, Any]) -> ToldFiles | None:
    """The `ToldFiles` the turn's context stored; None outside a run (every file its asker may open)."""
    told = state.get(TOLD_FILES_KEY)
    return told if isinstance(told, ToldFiles) else None


def own_files_only(state: Mapping[str, Any]) -> ToldFiles | None:
    """The turn's `ToldFiles` where they keep it to its own run's files, for a tool that sends, links or changes a file it
    is named; None for any other turn."""
    told = told_files_in(state)
    return told if told is not None and told.this_run_only else None


__all__ = [
    "PICKED_FILES_KEY",
    "THIS_RUN_FILES_KEY",
    "TOLD_FILES_KEY",
    "ToldFiles",
    "own_files_only",
    "picked_file_ids",
    "told_files_for",
    "told_files_in",
]
