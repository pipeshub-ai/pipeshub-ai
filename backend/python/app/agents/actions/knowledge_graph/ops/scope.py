"""KnowledgeScope — the single, authoritative scope resolver.

Replaces three divergent inline scope-derivation blocks:
  - knowledge_graph._get_scoping (lines 147-176)
  - knowledge_hub.list_files     (lines 301-347)
  - retrieval filter-group builder (lines 288-362)

All three checked the same three priority sources in the same order but
each differed in return type, sentinel handling, and catalog fallback.
This module is the canonical implementation; call sites import
``resolve_scope`` and delegate entirely.

Security invariant (unchanged from each original):
  The returned scope is always a *subset* of what the agent's configured
  knowledge grants.  ``narrow_to`` never widens — if the caller passes ids
  not in scope the method falls back to the full agent scope rather than
  expanding to org-wide records.
"""
from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.modules.retrieval.turn_filters import (
    TURN_DATES_NOTE,
    turn_window,
    window_cursor,
)
from app.services.graph_db.interface.graph_db_provider import (
    SCOPE_CARRIED_FILTER_KEYS,
    SELECTION_APPS_FILTER_KEY,
    SELECTION_FILTER_KEYS,
    STRICT_SCOPE_FILTER_KEY,
)
from app.utils.error_class import error_text
from app.utils.record_access import knowledge_user_id_of, read_as_agent

if TYPE_CHECKING:
    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.retrieval.selection_scope import NamedNode
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

_NO_KB_SENTINEL = "NO_KB_SELECTED"
#: The current turn's readable attachments as virtual record ids, which chat
#: mode also adds to ``filters["kb"]`` so search covers them.
ATTACHMENT_RECORD_IDS_KEY = "attachment_record_ids"


# ---------------------------------------------------------------------------
# Core dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KnowledgeScope:
    """Immutable, validated agent scope resolved from ChatState."""

    app_ids: tuple[str, ...]
    kb_ids: tuple[str, ...]
    #: Filter keys carried to the retrieval service as they came: a selection
    #: below app level, and an agent's or project's allow-list.
    passthrough: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def has_selection(self) -> bool:
        return any(key in self.passthrough for key in SELECTION_FILTER_KEYS)

    def is_empty(self) -> bool:
        return not self.app_ids and not self.kb_ids and not self.has_selection

    def narrow_to(self, requested: Sequence[str] | None) -> "KnowledgeScope":
        """Return a scope restricted to *requested* ids.

        Rules:
        - ``None`` / empty → return self (no narrowing requested).
        - Intersection non-empty → return that intersection.
        - Intersection empty (hallucinated ids) → return self as fallback
          so the search space is never accidentally empty.
        """
        # A selection below app level is the scope as the user set it: its
        # nodes are not known per app here, so it is not narrowed by app.
        if not requested or self.has_selection:
            return self
        requested_set = frozenset(requested)
        new_apps = tuple(a for a in self.app_ids if a in requested_set)
        new_kbs = tuple(k for k in self.kb_ids if k in requested_set)
        if not new_apps and not new_kbs:
            return self
        return KnowledgeScope(app_ids=new_apps, kb_ids=new_kbs, passthrough=self.passthrough)

    def to_filter_groups(self) -> dict[str, list[str]]:
        """Build the ``filter_groups`` dict the retrieval service expects.

        Empty KB list means ``[]`` — no KB restriction.  The ``NO_KB_SELECTED``
        sentinel is only used in single-source fan-out calls (see
        ``to_filter_groups_for_source``), where scoping to one app must
        explicitly exclude KB results.
        """
        return {
            "apps": list(self.app_ids),
            "kb": list(self.kb_ids),
            **self._passthrough_groups(),
        }

    def _passthrough_groups(self) -> dict[str, list[str]]:
        return {key: list(ids) for key, ids in self.passthrough.items()}

    def to_filter_groups_for_source(
        self,
        app_id: str | None = None,
        kb_id: str | None = None,
        *,
        placeholder_agent: bool = False,
    ) -> dict[str, list[str]]:
        """Single-source filter group for fan-out searches.

        When isolating one app, use ``NO_KB_SELECTED`` so the retrieval
        service does not mix in KB results (unless this is a placeholder agent,
        which has no curated KB filter and should not restrict the KB side).
        """
        no_kb = [] if placeholder_agent else [_NO_KB_SENTINEL]
        if app_id:
            return {"apps": [app_id], "kb": no_kb, **self._passthrough_groups()}
        if kb_id:
            return {"apps": [], "kb": [kb_id], **self._passthrough_groups()}
        return self.to_filter_groups()


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------


def browsable_app_ids(state: "ChatState", scope: KnowledgeScope) -> list[str]:
    """The scope's whole apps a listing may filter by connector id: connectors
    and knowledge bases alike, since a knowledge base is an app whose id is its
    records' ``connectorId``. A chat-mode turn adds its attachments' virtual
    record ids to ``kb``; they are not apps, and as a connector filter they
    would hide everything."""
    attached = set(state.get(ATTACHMENT_RECORD_IDS_KEY) or ())
    return [i for i in dict.fromkeys([*scope.app_ids, *scope.kb_ids]) if i not in attached]


def selected_node_ids(state: "ChatState") -> list[str]:
    """Every node the turn's selection below app level names, whole apps and
    collections included, without the attachments chat mode adds to ``kb``."""
    filters = state.get("filters") or {}
    attached = set(state.get(ATTACHMENT_RECORD_IDS_KEY) or ())
    return list(dict.fromkeys(
        i for key in ("apps", "kb", *SELECTION_FILTER_KEYS) for i in filters.get(key) or ()
        if isinstance(i, str) and i and i != _NO_KB_SENTINEL and i not in attached
    ))


def turn_picked_sources(state: "ChatState") -> bool:
    """Whether the turn is limited to sources the user picked (or a project's,
    under ``strictScope``), not counting the attachments chat mode adds."""
    return _turn_picked_apps(state) is not None


def _clean_kb(raw: list[str]) -> tuple[str, ...]:
    return tuple(k for k in raw if k and k != _NO_KB_SENTINEL)


def _has_selection(filters: Mapping[str, object]) -> bool:
    return any(filters.get(key) for key in SELECTION_FILTER_KEYS)


def _navigation_is_limited(state: "Mapping[str, object]") -> bool:
    """Whether a navigate answer has to stay inside a selection, a picked app,
    or a saved agent's or a project's sources."""
    filters = state.get("filters") or {}
    return (
        _has_selection(filters)
        or _turn_picked_apps(state) is not None
        or any(key in filters for key in SCOPE_CARRIED_FILTER_KEYS)
    )


def _turn_picked_apps(state: "Mapping[str, object]") -> frozenset[str] | None:
    """``_picked_apps`` without the attachments chat mode adds to ``kb``: they
    are part of the question, and as picked apps they would hide every source.
    A project's strict scope keeps what it names."""
    filters = state.get("filters") or {}
    picked = _picked_apps(filters)
    if picked is None or filters.get(STRICT_SCOPE_FILTER_KEY):
        return picked
    return (picked - set(state.get(ATTACHMENT_RECORD_IDS_KEY) or ())) or None


def _picked_apps(filters: Mapping[str, object]) -> frozenset[str] | None:
    """The whole apps a turn without a selection is limited to, as search is:
    ``apps`` and ``kb`` (a project's apps narrowed by the picker), where an
    empty list under ``strictScope`` means none. None when nothing was picked."""
    if _has_selection(filters):
        return None
    picked = frozenset((*(i for i in filters.get("apps") or () if i), *_clean_kb(list(filters.get("kb") or ()))))
    return picked if picked or filters.get(STRICT_SCOPE_FILTER_KEY) else None


def search_scope(state: "ChatState") -> KnowledgeScope:
    """The scope a content search runs in.

    The turn's curated filters, with a selection below app level and an
    allow-list carried along. The universal agent's filters are synthetic, so
    without a selection it searches its configured sources instead.
    """
    filters: dict = state.get("filters", {}) or {}
    passthrough = {
        key: tuple(filters[key])
        for key in (*SELECTION_FILTER_KEYS, SELECTION_APPS_FILTER_KEY)
        if filters.get(key)
    }
    # A bound that lists nothing still bounds: it admits nothing.
    passthrough.update({key: tuple(filters[key] or ()) for key in SCOPE_CARRIED_FILTER_KEYS if key in filters})
    if state.get("is_placeholder_agent", False) and not _has_selection(filters):
        apps, kbs = state.get("apps") or [], state.get("kb") or []
    else:
        apps, kbs = filters.get("apps") or [], filters.get("kb") or []
    return KnowledgeScope(app_ids=tuple(apps), kb_ids=_clean_kb(list(kbs)), passthrough=passthrough)


def derive_scope(state: "ChatState") -> KnowledgeScope:
    """Synchronous scope derivation — priorities 1-3 only (no I/O).

    Used by navigate() and lookup_record() which are already inside async
    methods and need only the cached state data.  list_files() and the
    retrieval builder use the async ``resolve_scope`` when they need the
    catalog fallback.

    This is the per-app view. With a selection below app level it is the apps
    the selection touches; a content search uses ``search_scope`` instead.
    """
    from app.modules.agents.qna.chat_state import (
        _extract_kb_app_ids,
        _extract_knowledge_connector_ids,
    )

    turn_filters: dict = state.get("filters") or {}
    if _has_selection(turn_filters):
        touched = [*(turn_filters.get("apps") or []), *(turn_filters.get(SELECTION_APPS_FILTER_KEY) or [])]
        return KnowledgeScope(
            app_ids=tuple(dict.fromkeys(touched)),
            kb_ids=_clean_kb(list(turn_filters.get("kb") or [])),
        )

    app_ids: list[str] = list(state.get("apps") or [])
    raw_kb: list[str] = list(state.get("kb") or [])
    kb_ids: list[str] = list(_clean_kb(raw_kb))

    if not app_ids or not kb_ids:
        filters: dict = state.get("filters") or {}
        if not app_ids:
            app_ids = list(filters.get("apps") or [])
        if not kb_ids:
            kb_ids = list(_clean_kb(filters.get("kb") or []))

    if not app_ids and not kb_ids:
        knowledge = state.get("agent_knowledge") or []
        app_ids = _extract_knowledge_connector_ids(knowledge)
        kb_ids = _extract_kb_app_ids(knowledge)

    return KnowledgeScope(app_ids=tuple(app_ids), kb_ids=tuple(kb_ids))


async def chat_attachment_ids(
    state: "Mapping[str, object]",
    graph_provider: "IGraphDBProvider",
    org_id: str,
    node_ids: Sequence[str],
) -> set[str]:
    """Of ``node_ids``, the files attached to this conversation, in this turn
    or an earlier one, that are real chat uploads of this org and not in the
    trash. They are part of the question, not of the sources, so no limit of
    the turn holds them."""
    from app.config.constants.arangodb import CollectionNames
    from app.utils.attachment_utils import is_chat_attachment

    earlier = [
        attachment
        for turn in state.get("previous_conversations") or [] if isinstance(turn, dict)
        for attachment in turn.get("attachments") or []
    ]
    attached = {
        attachment.get("recordId")
        for attachment in [*(state.get("attachments") or []), *earlier]
        if isinstance(attachment, dict)
    } & set(node_ids)
    if not attached:
        return set()
    # The client names an attachment's recordId: only a real chat upload of
    # this org passes the scope as an attachment.
    rows = await graph_provider.get_nodes_by_field_in(
        CollectionNames.RECORDS.value, "id", sorted(attached),
        return_fields=["id", "orgId", "origin", "connectorId", "isDeleted"], raise_on_error=True,
    )
    # Live as every store reads it: only a stored ``true`` is in the trash.
    return {
        row.get("id") or row.get("_key") for row in rows or []
        if is_chat_attachment(row, org_id) and row.get("isDeleted") is not True
    }


# Permission lookups at once; a fetch or a send names a few files.
_OWNER_LOOKUPS_AT_ONCE = 8


async def askers_own_uploads(
    state: "Mapping[str, object]",
    graph_provider: "IGraphDBProvider",
    org_id: str,
    node_ids: Sequence[str],
) -> set[str]:
    """Of ``node_ids``, the files a service agent's run reads as the person asking: their own uploads to this chat.

    Such a run reads knowledge as the agent (``read_as_agent``), which holds no permission on a file the person
    attached. An id counts only when it is attached to this conversation and is a live upload of this org
    (``chat_attachment_ids``), the person can open it now, and they are its owner: a file another member attached, or
    one only shared with them, is still the agent's to open or not. Empty for any other run, which reads as the person
    already. A read that fails raises, so nothing is opened on a guess.
    """
    if not read_as_agent(state):
        return set()
    attached = await chat_attachment_ids(state, graph_provider, org_id, node_ids)
    if not attached:
        return set()
    from app.config.constants.arangodb import CollectionNames
    from app.utils.concurrency import gather_with_concurrency

    asker = await graph_provider.get_user_by_user_id(str(state["user_id"]), raise_on_error=True, org_id=org_id)
    asker_key = (asker or {}).get("_key") or (asker or {}).get("id")
    if not asker_key:
        return set()
    access = await graph_provider.check_access(asker_key, org_id, node_ids=sorted(attached))
    opened = sorted(attached & set(access.node_ids))
    edges = await gather_with_concurrency(_OWNER_LOOKUPS_AT_ONCE, *(
        graph_provider.get_edge(
            from_id=asker_key, from_collection=CollectionNames.USERS.value,
            to_id=record_id, to_collection=CollectionNames.RECORDS.value,
            collection=CollectionNames.PERMISSION.value, raise_on_error=True,
        )
        for record_id in opened
    ))
    return {record_id for record_id, edge in zip(opened, edges, strict=True) if edge and edge.get("role") == "OWNER"}


async def ids_within_scope(
    state: "ChatState",
    graph_provider: "IGraphDBProvider",
    user_key: str,
    org_id: str,
    node_ids: Sequence[str],
    *,
    with_people: bool = True,
    with_dates: bool = False,
) -> set[str]:
    """Of ``node_ids``, those inside the turn's scope: inside the selection
    below app level, or the whole apps picked without one, and inside every
    bound. All of them for a turn with none of these.

    It narrows, it does not grant: on a turn with no selection, picked apps or
    bound no access check runs here, and the people gate keeps records that are
    not indexed yet without one. Every caller must still check that the reader
    may open what it returns.

    For the tools that reach a record by name or by id, which no vector
    filter narrows. A file the user attached to this conversation, in this
    turn or an earlier one, is always readable: it is part of the question,
    not of the sources. The turn's people hold for every content record
    (``turn_people.ids_by_turn_people``) unless ``with_people`` is False, for
    a caller that tells the two refusals apart. ``with_dates`` (with
    ``with_people``) holds them to the turn's dates too (``ids_by_turn_dates``):
    for the reads by id whose records the answer cites; a listing's rows are
    already dated by its own query.
    """
    from app.agents.actions.knowledge_graph.ops.turn_people import ids_by_turn_people
    from app.modules.retrieval.selection_scope import (
        SelectionScope,
        resolve_request_scopes,
    )

    filters = state.get("filters") or {}
    ids = [node_id for node_id in dict.fromkeys(node_ids) if node_id]
    picked = _turn_picked_apps(state)
    scoped = _has_selection(filters) or picked is not None or any(key in filters for key in SCOPE_CARRIED_FILTER_KEYS)
    if not ids:
        return set()
    scopes = None
    if not scoped:
        # No scope key in the request: a scope an edition adds (``extra_request_scopes``) may still bound the ids.
        _, scopes = await resolve_request_scopes(graph_provider, user_key, org_id, filters)
    if scoped or scopes:
        attached = await chat_attachment_ids(state, graph_provider, org_id, ids)
        if scopes is None:
            _, scopes = await resolve_request_scopes(graph_provider, user_key, org_id, filters)
        if picked is not None:
            scopes = [*scopes, SelectionScope(app_ids=picked)]
        access = await graph_provider.check_access(user_key, org_id, node_ids=ids, scopes=scopes)
        inside = set(access.node_ids_in_scope) | attached
    else:
        inside = set(ids)
    if not with_people:
        return inside
    # The turn's people hold here too, so every tool that checks ids against the turn holds to them.
    held = await ids_by_turn_people(state, graph_provider, org_id, ids)
    if held is not None:
        inside &= held
    dated = await ids_by_turn_dates(state, graph_provider, org_id, list(inside)) if with_dates else None
    return inside if dated is None else inside & dated


def turn_dates_of(state: "Mapping[str, object] | None") -> dict | None:
    """The turn's own dates (never a tool's), or None without any."""
    from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY

    window = (state or {}).get(TURN_TIME_RANGE_STATE_KEY)
    return dict(window) if isinstance(window, Mapping) and window else None


# What a record's dates are read from to hold it to the turn's dates as search does (``outside_dates.outside_bounds``).
_DATE_FIELDS = (
    "id", "isFile", "mimeType", "sourceCreatedAtTimestamp", "sourceLastModifiedTimestamp", "sourceTimestampOrigin",
)


async def ids_by_turn_dates(
    state: "Mapping[str, object] | None",
    graph_provider: "IGraphDBProvider",
    org_id: str,
    node_ids: Sequence[str],
) -> set[str] | None:
    """Of ``node_ids``, those the turn's dates let a read by id return; None for a turn without dates (all of them).

    Search holds a dated turn's records to its dates; a record reached by id (``fetch_record``, ``lookup_record``,
    the record ``navigate`` opens) is held to them the same way (``outside_dates.outside_bounds``), so an answer never
    cites a record from outside them whichever tool reached it. A file attached to this conversation, a folder,
    a record group and an app always pass, as under the turn's people, and by the same rule: an id counts only when
    the store names it as a live node of the turn's org (``turn_people._org_node_kinds``); an id with a NUL byte names
    nothing. It only narrows.

    Raises:
        PermissionVerificationUnavailableError: the records' dates or the node kinds could not be read.
    """
    window = turn_dates_of(state)
    if window is None:
        return None
    from app.agents.actions.knowledge_graph.ops.outside_dates import outside_bounds
    from app.agents.actions.knowledge_graph.ops.people_args import _org_bound
    from app.agents.actions.knowledge_graph.ops.turn_people import _org_node_kinds
    from app.config.constants.arangodb import CollectionNames
    from app.exceptions.graph_db_exceptions import (
        PermissionVerificationUnavailableError,
    )
    from app.modules.pipeline.parse_now import is_folder_record

    # No stored id holds a NUL byte (PostgreSQL text refuses one), so such an id names nothing: refused unread.
    ids = [i for i in dict.fromkeys(node_ids) if i and "\x00" not in i]
    if not ids:
        return set()
    try:
        with _org_bound(org_id):
            kept = await chat_attachment_ids(state or {}, graph_provider, org_id, ids)
            rest = [i for i in ids if i not in kept]
            kinds = await _org_node_kinds(graph_provider, org_id, rest) if rest else {}
            asked = [i for i in rest if kinds.get(i) == CollectionNames.RECORDS.value]
            rows = await graph_provider.get_nodes_by_field_in(
                CollectionNames.RECORDS.value, "id", asked, return_fields=list(_DATE_FIELDS), raise_on_error=True,
            ) if asked else []
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    wanted = set(asked)
    records = {
        key: row for row in rows or [] if isinstance(row, dict)
        and (key := str(row.get("id") or row.get("_key"))) in wanted
    }
    containers = (CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value)
    return kept | {
        i for i in rest
        if kinds.get(i) in containers
        or (i in records and (is_folder_record(records[i]) or not outside_bounds(records[i], window)))
    }


async def ids_by_turn_filters(
    state: "Mapping[str, object] | None",
    graph_provider: "IGraphDBProvider",
    org_id: str,
    node_ids: Sequence[str],
) -> set[str] | None:
    """Of ``node_ids``, those the turn's people and dates both let a tool return or name; None for a turn with
    neither. The check for the records named beside one that is read (``admit_ids``). On a service agent's run they
    are held to the agent's sources too: whoever runs it reads the answer, on the agent's identity.

    Raises:
        PermissionVerificationUnavailableError: the people scope or the records' dates could not be read.
    """
    from app.agents.actions.knowledge_graph.ops.turn_people import ids_by_turn_people

    kept: set[str] | None = None
    if state is not None and state.get("service_agent"):
        from app.modules.retrieval.selection_scope import resolve_user_key

        user_key = await resolve_user_key(graph_provider, knowledge_user_id_of(state), org_id)
        if not user_key:
            return set()
        kept = await ids_within_scope(state, graph_provider, user_key, org_id, node_ids, with_people=False)
    for gate in (ids_by_turn_people, ids_by_turn_dates):
        held = await gate(state, graph_provider, org_id, node_ids if kept is None else sorted(kept))
        if held is not None:
            kept = held
    return kept


async def ids_refused_by_turn_filters(
    state: "Mapping[str, object]",
    graph_provider: "IGraphDBProvider",
    user_key: str,
    org_id: str,
    node_ids: Sequence[str],
    *,
    caller_key: str | None = None,
) -> set[str]:
    """Of ``node_ids`` (refused by ``ids_within_scope``), those refused only by the filters the user set on the turn
    (its people or dates): inside its sources, outside a switched-off demo app, and readable by the reader and by
    the person a run acts for (``caller_key``, else the turn's ``callerUserId``). Saying such a record is outside
    the filters names nothing the person could not open; any other refusal still reads as an id that does not exist.

    Raises:
        PermissionVerificationUnavailableError: the access check failed.
    """
    from app.agents.actions.knowledge_graph.ops.turn_people import turn_people_clauses
    from app.harness.knowledge.caller import UNRESOLVED_CALLER

    ids = [i for i in dict.fromkeys(node_ids) if i]
    if not ids or (turn_people_clauses(state) is None and turn_dates_of(state) is None):
        return set()
    inside = await ids_within_scope(state, graph_provider, user_key, org_id, ids, with_people=False)
    shown = await ids_not_in_hidden_apps(state, graph_provider, [i for i in ids if i in inside])
    readable = await ids_the_user_can_read(graph_provider, user_key, org_id, shown)
    caller_key = caller_key or await turn_caller_key(state, graph_provider, org_id)
    if caller_key == UNRESOLVED_CALLER:
        return set()
    if caller_key and caller_key != user_key and readable:
        readable &= await ids_the_user_can_read(graph_provider, caller_key, org_id, sorted(readable))
    return readable


async def turn_caller_key(
    state: "Mapping[str, object]", graph_provider: "IGraphDBProvider", org_id: str,
) -> str | None:
    """The graph key of the person a service-account run acts for (``callerUserId``): None without one, and
    ``UNRESOLVED_CALLER`` when one is named but not found, so nothing reads as theirs.

    Raises:
        PermissionVerificationUnavailableError: the lookup failed (never read as a missing caller).
    """
    from app.harness.knowledge.caller import UNRESOLVED_CALLER, caller_user_id_of
    from app.modules.retrieval.selection_scope import resolve_user_key

    caller = caller_user_id_of(state.get("user_info"))
    if not caller:
        return None
    return await resolve_user_key(graph_provider, caller, org_id) or UNRESOLVED_CALLER


async def ids_not_in_hidden_apps(
    state: "Mapping[str, object]", graph_provider: "IGraphDBProvider", record_ids: list[str],
) -> list[str]:
    """``record_ids`` less a switched-off demo app and its records, which every browse treats as not there.

    Raises:
        PermissionVerificationUnavailableError: the records could not be read.
    """
    from app.config.constants.arangodb import CollectionNames
    from app.exceptions.graph_db_exceptions import (
        PermissionVerificationUnavailableError,
    )
    from app.modules.demo_data.chat import excluded_app_ids

    hidden = excluded_app_ids(dict(state))
    if not hidden or not record_ids:
        return record_ids
    try:
        rows = await graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORDS.value, "id", record_ids, return_fields=["id", "connectorId"], raise_on_error=True,
        )
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    out = {str(row.get("id")) for row in rows or [] if isinstance(row, dict) and row.get("connectorId") in hidden}
    return [i for i in record_ids if i not in out and i not in hidden]


async def ids_the_user_can_read(
    graph_provider: "IGraphDBProvider",
    user_key: str,
    org_id: str,
    node_ids: Sequence[str],
) -> set[str]:
    """Of ``node_ids``, those ``check_access`` says this user can read.

    A turn that is limited uses ``ids_within_scope`` instead: that check
    applies the limit as well as this one.
    """
    ids = [node_id for node_id in dict.fromkeys(node_ids) if node_id]
    if not ids:
        return set()
    access = await graph_provider.check_access(user_key, org_id, node_ids=ids)
    return set(access.node_ids)


NOT_SYNCED = "(not synced)"
"""What a placeholder is called in a reply: nobody can open it, so its own name is not given."""


async def placeholder_ids_among(
    graph_provider: "IGraphDBProvider", user_key: str, org_id: str, node_ids: Iterable[str],
) -> set[str]:
    """Of ``node_ids``, the placeholders."""
    ids = [node_id for node_id in dict.fromkeys(node_ids) if node_id]
    if not ids:
        return set()
    access = await graph_provider.check_access(user_key, org_id, node_ids=ids)
    return set(getattr(access, "placeholder_ids", None) or ())


def hide_placeholder_names(items: Iterable[Any] | None) -> set[str]:
    """Take the name and link off the placeholders of a listing, and return their ids. They stay in it, so what is
    below them can still be reached."""
    ids: set[str] = set()
    for item in items or ():
        if getattr(item, "isPlaceholder", None) is True:
            item.name = NOT_SYNCED
            item.webUrl = None
            ids.add(item.id)
    return ids


async def navigation_nameable_ids(
    state: "ChatState",
    graph_provider: "IGraphDBProvider",
    user_key: str,
    org_id: str,
    *,
    ancestor_ids: Sequence[str],
    row_ids: Sequence[str],
    related_ids: Sequence[str],
) -> tuple[set[str] | None, set[str], set[str]]:
    """Ancestor ids, child ids, and related ids a navigate answer may name.

    Ancestors are ``None`` when the turn has no limit: the listing's trail
    already keeps only ancestors this user can open, and cutting it would
    hide where the node sits. A limit cuts the trail at that limit, so a
    parent outside it is not named and the sibling hint cannot point at it.
    Children are always checked. The listing is not told the conversation's
    limit, and a child the user cannot read must not be offered to fetch.
    """
    if _navigation_is_limited(state):
        asked = list(dict.fromkeys([*ancestor_ids, *row_ids, *related_ids]))
        allowed = await ids_within_scope(state, graph_provider, user_key, org_id, asked) if asked else set()
        return allowed, allowed, allowed
    from app.agents.actions.knowledge_graph.ops.turn_people import ids_by_turn_people

    readable = await ids_the_user_can_read(graph_provider, user_key, org_id, row_ids)
    related = {node_id for node_id in related_ids if node_id}
    held = await ids_by_turn_people(state, graph_provider, org_id, [*ancestor_ids, *row_ids, *related_ids])
    if held is None:
        return None, readable, related
    # A record named on the trail is a record the answer names: the turn's people hold for it as for the rows.
    return {node_id for node_id in ancestor_ids if node_id in held}, readable & held, related & held


async def ids_outside_scope(
    state: "Mapping[str, object]",
    graph_provider: "IGraphDBProvider",
    user_id: str,
    org_id: str,
    record_ids: Sequence[str],
    *,
    with_dates: bool = False,
) -> list[str]:
    """Of ``record_ids``, those the turn may not read: outside the selection
    below app level, outside a saved agent's or a project's sources, or not by
    the turn's people (or, ``with_dates``, outside its dates). None for a turn
    with none of these, without asking the graph."""
    from app.agents.actions.knowledge_graph.ops.turn_people import turn_people_clauses

    filters = state.get("filters") or {}
    scoped = (
        _has_selection(filters) or _turn_picked_apps(state) is not None
        or any(key in filters for key in SCOPE_CARRIED_FILTER_KEYS)
        or turn_people_clauses(state) is not None
        or (with_dates and turn_dates_of(state) is not None)
    )
    if not scoped:
        return []
    from app.modules.retrieval.selection_scope import resolve_user_key

    user_key = await resolve_user_key(graph_provider, user_id, org_id)
    if not user_key:
        return list(record_ids)
    inside = await ids_within_scope(state, graph_provider, user_key, org_id, record_ids, with_dates=with_dates)
    return [record_id for record_id in record_ids if record_id not in inside]


async def resolve_scope(
    state: "ChatState",
    *,
    allow_catalog_fallback: bool = False,
) -> KnowledgeScope:
    """Derive the agent's knowledge scope from ChatState.

    Priority order (same as each original implementation):
    1. ``state["apps"]`` / ``state["kb"]`` — pre-extracted by create_chat_state.
    2. ``state["filters"]["apps"]`` / ``state["filters"]["kb"]`` — route filter.
    3. Re-derive from ``state["agent_knowledge"]`` (legacy fallback).
    4. If ``allow_catalog_fallback`` and still empty: query the ConnectorCatalog
       (the path knowledge_hub.list_files took in chat-mode; navigate/search do
       not need it because they handle the empty-scope case differently).

    Returns an empty ``KnowledgeScope`` for chat-mode agents that have no
    per-agent knowledge configured.  Callers decide what "empty" means for them.
    """
    scope = derive_scope(state)
    # A selection below app level that touches no app must stay empty.
    if scope.is_empty() and allow_catalog_fallback and not _has_selection(state.get("filters") or {}):
        catalog_scope = await _catalog_fallback(state)
        if catalog_scope is not None:
            return catalog_scope
    return scope


async def _catalog_fallback(state: "ChatState") -> KnowledgeScope | None:
    """Last-resort: derive scope from the ConnectorCatalog for chat-mode agents."""
    if not state.get("has_knowledge"):
        return None
    graph_provider = state.get("graph_provider")
    if not graph_provider:
        return None
    try:
        from app.agents.actions.knowledge_graph.catalog import ConnectorCatalog

        user_id = knowledge_user_id_of(state)
        org_id = state.get("org_id", "")
        user = await graph_provider.get_user_by_user_id(user_id=user_id, org_id=org_id)
        user_key = (user.get("_key") or user.get("id")) if user else None
        if not user_key:
            return None
        catalog = await ConnectorCatalog.build(
            state,
            graph_provider=graph_provider,
            user_key=user_key,
            org_id=org_id,
        )
        app_ids = tuple(catalog.connector_ids())
        return KnowledgeScope(app_ids=app_ids, kb_ids=())
    except Exception as err:
        logger.warning("resolve_scope: catalog fallback failed: %s", error_text(err))
        return None


# ---------------------------------------------------------------------------
# Browsing under a selection below app level
# ---------------------------------------------------------------------------

# A conversation is limited by what the user selected or by what a saved agent
# or a project may search; the wording fits both.
SELECTION_BROWSE_HINT = (
    "This conversation is limited to specific folders or items, listed in the prompt. "
    "Pass one of their ids as node_id, or call knowledgegraph__list_files(query=..., "
    "source_ids=[<id>]) to find something inside one by name."
)
# A name passed as node_id ("Launch SaaS") lands here as often as a real id
# outside the limit, so the text says what node_id takes.
NODE_ID_HINT = (
    "node_id takes an id from list_files, navigate or search results, not a name; "
    "to find an item by name, call knowledgegraph__list_files(query=...)."
)
# One text whether the id is unknown or outside the limit: telling them apart
# would show a connected app what exists beyond what it may see.
SELECTION_OUTSIDE_MESSAGE = f"No item with that id is inside what this conversation is limited to. {NODE_ID_HINT}"
NODE_NOT_FOUND_MESSAGE = f"No item this user can open has that id. {NODE_ID_HINT}"
# A record the user can open that the filters they set on this conversation (people, dates) leave out: a normal
# answer, not a failure, so the model neither retries it nor reads it as missing. It names the filter that left the
# record out (``outside_filters_message``), so the model does not call it an access restriction.
def _outside_filters_text(which: str) -> str:
    return (
        f"That record is outside the {which} set on this conversation, so it is not used here. "
        f"Do not cite it; answer from records inside the {which}, or tell the user it falls outside it."
    )


_FILTERS_BOTH = "date or people filters"
OUTSIDE_FILTERS_MESSAGE = _outside_filters_text(_FILTERS_BOTH)
OUTSIDE_DATE_FILTER_MESSAGE = _outside_filters_text("date filter")
OUTSIDE_PEOPLE_FILTER_MESSAGE = _outside_filters_text("people filter")
OUTSIDE_FILTERS_MESSAGES = frozenset(
    {OUTSIDE_FILTERS_MESSAGE, OUTSIDE_DATE_FILTER_MESSAGE, OUTSIDE_PEOPLE_FILTER_MESSAGE},
)


def turn_filter_name(state: "Mapping[str, object] | None") -> str:
    """Which of the turn's filters a record can be left out by: "date filter", "people filter", or both. Read from
    the turn's own filters only, so it says nothing about the record."""
    from app.agents.actions.knowledge_graph.ops.turn_people import turn_people_clauses

    dated = turn_dates_of(state) is not None
    people = turn_people_clauses(state) is not None  # type: ignore[arg-type]
    if dated and not people:
        return "date filter"
    if people and not dated:
        return "people filter"
    return _FILTERS_BOTH


def outside_filters_message(state: "Mapping[str, object] | None") -> str:
    """What to tell the model about a record only the turn's filters leave out, naming the filter."""
    return _outside_filters_text(turn_filter_name(state))


SELECTION_ALONE_MESSAGE = (
    "That item is part of this conversation on its own; what is under it is not."
)
_SELECTED_KINDS = {"apps": "app", "kb": "collection", "recordGroups": "record group"}
_SELECTED_RECORD_KEYS = frozenset({"records", "recordsExact"})


async def turn_filters_refusal(
    state: "ChatState", graph_provider: object, user_key: str, org_id: str, node_id: str,
) -> str | None:
    """Why the turn's people or dates refuse a browse of ``node_id`` (already inside its sources), or None. A node
    only those filters leave out is said to be, when the person can open it (``ids_refused_by_turn_filters``); any
    other reads as one that does not exist. A chat attachment and a container always pass."""
    from app.agents.actions.knowledge_graph.ops.turn_people import (
        ids_by_turn_people,
    )

    held = await ids_by_turn_people(state, graph_provider, org_id, [node_id])
    dated = await ids_by_turn_dates(state, graph_provider, org_id, [node_id])
    if all(kept is None or node_id in kept for kept in (held, dated)):
        return None
    refused = await ids_refused_by_turn_filters(state, graph_provider, user_key, org_id, [node_id])
    return outside_filters_message(state) if node_id in refused else NODE_NOT_FOUND_MESSAGE


async def selection_browse_refusal(
    state: "ChatState", graph_provider: object, user_key: str, org_id: str, node_id: str | None,
) -> str | None:
    """Why a browse of ``node_id`` is refused while the turn's selection is
    below app level, or None when it may go ahead. Only a node inside the
    selection may be browsed; without a node there is no root to list; and a
    record selected alone has nothing under it that belongs to the turn.
    Without a selection a named node must still be inside the picked apps and
    every bound, as for a read by id."""
    filters: dict = state.get("filters") or {}
    if not _has_selection(filters):
        if not node_id:
            return None
        inside = await ids_within_scope(state, graph_provider, user_key, org_id, [node_id], with_people=False)
        if node_id not in inside:
            return SELECTION_OUTSIDE_MESSAGE
        return await turn_filters_refusal(state, graph_provider, user_key, org_id, node_id)
    if not node_id:
        return SELECTION_BROWSE_HINT
    from app.modules.retrieval.selection_scope import resolve_request_scopes

    async def inside(turn_filters: dict) -> bool:
        _, scopes = await resolve_request_scopes(graph_provider, user_key, org_id, turn_filters)
        check = await graph_provider.check_access(user_key, org_id, node_ids=[node_id], scopes=scopes)
        return node_id in check.node_ids_in_scope

    if not await inside(filters):
        return SELECTION_OUTSIDE_MESSAGE
    # A selected node is held to the turn's people and dates too, as without a selection.
    refusal = await turn_filters_refusal(state, graph_provider, user_key, org_id, node_id)
    if refusal:
        return refusal
    if node_id in (filters.get("recordsExact") or []):
        # Still browsable when something else selected covers it with its subtree.
        others = {key: value for key, value in filters.items() if key != "recordsExact"}
        covered = any(others.get(key) for key in ("apps", "kb", "recordGroups", "records"))
        if not (covered and await inside(others)):
            return SELECTION_ALONE_MESSAGE
    return None


# The chat UI and the request validator both stop at 200 selected ids
# (`MAX_SELECTED_NODES`, `MAX_FILTER_IDS`). The page is that same cap, so a
# selection the product accepts fits in the prompt and a next page is rare.
# MCP list pagination leaves the page size to the server.
SELECTED_NODE_PAGE_SIZE = 200


def _selection_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode()).decode().rstrip("=")


def _selection_offset(cursor: str) -> int:
    padding = "=" * (-len(cursor) % 4)
    try:
        offset = int(base64.urlsafe_b64decode(cursor + padding))
    except (ValueError, binascii.Error) as exc:
        raise ValueError("unreadable selection cursor") from exc
    if offset < 0:
        raise ValueError("unreadable selection cursor")
    return offset


async def list_selected_nodes(
    state: "ChatState", graph_provider: object, user_id: str, org_id: str,
    *,
    cursor: str | None = None,
    page_size: int = SELECTED_NODE_PAGE_SIZE,
) -> str | None:
    """The turn's selection as a listing, or None when it is not below app
    level. Each line names one selected node the user can read and that a
    saved agent's and a project's sources admit."""
    from app.modules.retrieval.selection_scope import (
        readable_named_nodes,
        resolve_request_scopes,
        resolve_user_key,
    )

    filters: dict = state.get("filters") or {}
    if not _has_selection(filters):
        return None
    user_key = await resolve_user_key(graph_provider, user_id, org_id) or ""
    selected = {
        key: [i for i in filters.get(key) or [] if isinstance(i, str) and i and i != _NO_KB_SENTINEL]
        for key in ("apps", "kb", *SELECTION_FILTER_KEYS)
    }
    bound_filters = {key: filters[key] for key in SCOPE_CARRIED_FILTER_KEYS if key in filters}
    _, bounds = await resolve_request_scopes(graph_provider, user_key, org_id, bound_filters)
    lines: list[str] = []
    named_nodes = await readable_named_nodes(graph_provider, user_key, org_id, selected, bounds)
    from app.agents.actions.knowledge_graph.ops.turn_people import ids_by_turn_people

    held = await ids_by_turn_people(state, graph_provider, org_id, [named.id for named in named_nodes])
    if held is not None:
        named_nodes = [named for named in named_nodes if named.id in held]
    window = turn_window(state)
    if window is not None:
        # The turn's dates hold a selected record as a dated list_files holds it; a selected container (a folder
        # too) is listed whatever its own dates, as the listings below it are.
        before = len(named_nodes)
        by_ingest = getattr(graph_provider, "kh_dates_non_numbers_as_zero", True) is not False
        named_nodes = [named for named in named_nodes if not _dated_out(named, window, by_ingest=by_ingest)]
        dates_dropped = len(named_nodes) != before
    else:
        dates_dropped = False
    for named in named_nodes:
        kind = _SELECTED_KINDS.get(named.key) or named.node_type
        alone = " (this item only, nothing under it)" if named.key == "recordsExact" else ""
        lines.append(f"- {named.name} [{kind}] id={named.id}{alone}")
    if not lines:
        return " ".join(filter(None, (
            "Nothing this conversation is limited to is available.", TURN_DATES_NOTE if dates_dropped else "",
        )))
    page_size = max(1, page_size)
    try:
        start = _selection_offset(cursor) if cursor else 0
    except ValueError:
        return (
            "That cursor is not a page of this selection. The selection is listed in the "
            "prompt; to list it again, call knowledgegraph__list_files with no cursor and an empty query."
        )
    page = lines[start:start + page_size]
    if cursor and not page:
        return "There is no further page of this selection."
    from app.modules.agents.privacy.ledger import note_named

    # Only this page's nodes reach the model, so only they are named in the answer's label.
    note_named(state, nodes=[named.id for named in named_nodes[start:start + page_size] if named.id])
    nxt = start + len(page)
    # The offset counts this window's selection: the cursor names the window (list_files checks it before here).
    more = window_cursor(_selection_cursor(nxt), window) if nxt < len(lines) else None
    hint = (
        "Pass one of these ids to knowledgegraph__navigate to see what is inside it, "
        "to knowledgegraph__list_files(query=..., source_ids=[<id>]) to find something in it by name, "
        "or use knowledgegraph__search to search inside all of them; to search inside just one "
        "record group, pass its id as entity_ids to knowledgegraph__search or "
        "knowledgegraph__search_timeline."
    )
    if more or cursor:
        header = (
            f"This conversation is limited to these items "
            f"(showing {start + 1}–{nxt} of {len(lines)}):"
        )
    else:
        header = "This conversation is limited to these items:"
    parts = [header, *page, hint]
    if more:
        parts.append(
            f"More items follow. Call knowledgegraph__list_files with cursor=\"{more}\". "
            "The query can be anything; the cursor chooses the page."
        )
    elif cursor:
        parts.append("This is the last page.")
    if dates_dropped:
        parts.append(TURN_DATES_NOTE)
    return "\n".join(parts)


def _dated_out(named: "NamedNode", window: dict, *, by_ingest: bool = True) -> bool:
    """Whether ``named`` is a selected record the turn's dates leave out, as a dated ``list_files`` on the same store leaves
    it out: a folder stays whatever its own dates (``records_only``), and a record is dated by that listing's clock
    (``_listing_date``; ``by_ingest``: the store's ``kh_dates_non_numbers_as_zero``)."""
    if named.key not in _SELECTED_RECORD_KEYS or named.node_type == "folder":
        return False
    if str((named.doc or {}).get("recordType") or "").upper() == "FOLDER":
        return False
    from app.agents.actions.knowledge_graph.ops.time_range import (
        time_range_to_kh_filters,
    )

    dates = (
        _listing_date(named.doc or {}, "sourceCreatedAtTimestamp", "createdAtTimestamp", by_ingest=by_ingest),
        _listing_date(named.doc or {}, "sourceLastModifiedTimestamp", "updatedAtTimestamp", by_ingest=by_ingest),
    )
    for bounds, value in zip(time_range_to_kh_filters(window), dates):
        if not bounds:
            continue
        if value is None:       # a date the listing cannot read meets no bound (SQL NULL)
            return True
        after, before = bounds.get("gte"), bounds.get("lte")
        if (after is not None and value < after) or (before is not None and value > before):
            return True
    return False


def _listing_date(doc: Mapping, source: str, ingest: str, *, by_ingest: bool = True) -> float | None:
    """A record's date as the listing's query reads it, for every record, a collection item too: the source date when there
    is one (a stored 0 stays 0), else the ingest date, else 0. ``by_ingest`` (the store's ``kh_dates_non_numbers_as_zero``;
    Neo4j, ArangoDB: ``_cypher_kh_date``): a value that is not a number reads 0. Otherwise (PostgreSQL ``listing_ts``): it is
    missing (None), which no bound admits."""
    if by_ingest:
        value = doc.get(source)
        if value is None:
            value = doc.get(ingest)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0
    from app.services.graph_db.postgres.kg.model import listing_ts

    return listing_ts(doc, source, ingest)
