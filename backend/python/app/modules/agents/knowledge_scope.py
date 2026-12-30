"""The sources one agent turn may search.

A saved agent's configured knowledge is the ceiling for every turn: the chat's
source picker and a project scope may narrow it, never add to it. This matters
beyond product scoping because a service-account agent runs retrieval as its
creator, so a source id the caller adds would be searched with the creator's
permissions.

The one kind of id a saved agent accepts from outside its knowledge is a hidden
collection, which is what Node adds to ``kb`` for a project chat (the project's
linked files). It is admitted only when the caller, never the run-as identity,
holds a role on it. Python cannot see which project a collection belongs to, so
the bound is "a hidden collection the caller can read", not "this chat's
project". Retrieval still runs as the run-as identity, so for a service-account
agent an admitted collection returns only what the creator can also read.

A source may be limited to some of its record groups, folders or records
(``filters.recordGroups`` / ``filters.records`` on the knowledge entry). Such
a source is never searched as a whole: a turn that enables it searches those
nodes, and a selection the caller makes must lie under them.

The universal agent (``agentIdPlaceholder``) has no curated knowledge; its
filters are the caller's own selection, bounded by the caller's permissions.
"""
from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.agents.versions import AgentVersionStore
from app.config.constants.arangodb import AccessLimit, CollectionNames, Connectors
from app.connectors.core.base.data_processor.permission_sync_gate import (
    gated,
)
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.sources.custom_source.model import (
    is_custom_source as is_custom_source_app,
)
from app.core.org_context import org_of
from app.modules.agents.capability_summary import PROJECT_FILES_KEY
from app.modules.agents.qna.chat_state import (
    _extract_kb_app_ids,
    _extract_knowledge_connector_ids,
)
from app.modules.retrieval.selection_scope import SERVER_SET_FILTER_KEYS, has_selection
from app.services.graph_db.common.app_visibility import (
    is_app_deleting,
    is_app_served,
    is_only_off,
)
from app.services.graph_db.common.push_door import is_custom_source
from app.utils import error_class
from app.utils.connector_instances import fetch_user_connector_instances
from app.utils.user_lookup import get_caller_user, read_or_503

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from collections.abc import Set as AbstractSet
    from logging import Logger

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

NO_KB_SELECTED_FILTER = "NO_KB_SELECTED"

# Ids looked up in one batched query. A project scope sends its collections
# with the hidden one last, so the bound must comfortably exceed a project's
# collection count or the one that matters is never looked at.
MAX_COLLECTION_CANDIDATES = 50
# Hidden collections permission-checked per turn; a project chat adds one.
MAX_CALLER_COLLECTIONS = 5


@dataclass(frozen=True)
class AgentScope:
    filters: dict[str, Any]
    dropped_app_ids: tuple[str, ...] = ()
    dropped_kb_ids: tuple[str, ...] = ()
    #: Everything a saved agent may search, as ``apps`` (whole sources),
    #: ``recordGroups`` and ``records``. Empty for the universal agent, which
    #: has no bound of its own.
    sources: dict[str, list[str]] = field(default_factory=dict)
    #: Sources whose stored limit could not be read; they are not searched.
    unreadable_source_ids: tuple[str, ...] = ()


_NARROWING_KEYS = ("recordGroups", "records")


class UnreadableSourceLimitError(ValueError):
    """A knowledge source's stored ``filters`` are not a limit that can be applied."""


def read_source_limit(stored: object) -> dict[str, list[str]]:
    """The record groups and records a knowledge source's ``filters`` list;
    empty lists when they list none.

    Raises:
        UnreadableSourceLimitError: the value is not an object (or the JSON
            text of one), or a list in it is not a list of ids. Such a limit
            must be refused when saved and must limit the source to nothing
            when read: it never means the whole source.
    """
    if isinstance(stored, str):
        if not stored.strip():
            return {key: [] for key in _NARROWING_KEYS}
        try:
            stored = json.loads(stored)
        except ValueError as exc:
            raise UnreadableSourceLimitError from exc
    if stored is None or stored == []:
        return {key: [] for key in _NARROWING_KEYS}
    if not isinstance(stored, dict):
        raise UnreadableSourceLimitError
    limit: dict[str, list[str]] = {}
    for key in _NARROWING_KEYS:
        ids = stored.get(key)
        if ids is None:
            limit[key] = []
        elif isinstance(ids, list) and all(isinstance(i, str) and i.strip() for i in ids):
            limit[key] = list(dict.fromkeys(i.strip() for i in ids))
        else:
            raise UnreadableSourceLimitError
    return limit


def _narrowed_to(entry: dict[str, Any], source_ids: set[str]) -> dict[str, list[str]] | None:
    """The record groups and records a knowledge source is limited to, or None
    for a whole source. A stored limit that cannot be read limits the source
    to nothing. An id that is itself a source is not a limit: agents saved
    before each collection became its own source listed the collection there.
    """
    # The stored text is read here: the graph's parsed copy turns a value it
    # cannot parse into "no filters".
    stored = entry.get("filters")
    if not (isinstance(stored, str) and stored.strip()):
        stored = entry.get("filtersParsed", stored)
    try:
        limit = read_source_limit(stored)
    except UnreadableSourceLimitError:
        return {key: [] for key in _NARROWING_KEYS}
    limit = {key: [i for i in ids if i not in source_ids] for key, ids in limit.items()}
    return limit if any(limit.values()) else None


def source_reach(entries: Iterable[object]) -> dict[str, tuple[tuple[str, ...], ...] | None]:
    """What each knowledge source lets an agent search, read the way search reads
    it: ``None`` for a whole source, else its sorted record groups and records.
    Two spellings of the same reach compare equal, so a save that resends an
    agent's sources unchanged is not mistaken for a change.
    """
    items = [e for e in entries if isinstance(e, dict) and str(e.get("connectorId") or "").strip()]
    source_ids = {str(e["connectorId"]).strip() for e in items}
    reach: dict[str, tuple[tuple[str, ...], ...] | None] = {}
    for entry in items:
        source = str(entry["connectorId"]).strip()
        limit = _narrowed_to(entry, source_ids)
        # As in resolve_agent_filters: a source listed twice is searched with its
        # last limit, and a whole-source entry does not lift an earlier limit.
        if limit is None:
            reach.setdefault(source, None)
        else:
            reach[source] = tuple(tuple(sorted(limit[key])) for key in _NARROWING_KEYS)
    return reach


def _clean_ids(values: Iterable[object]) -> list[str]:
    return list(dict.fromkeys(v.strip() for v in values if isinstance(v, str) and v.strip()))


def _requested_ids(value: object) -> list[str] | None:
    """``None`` when the bucket was not given; otherwise its distinct ids."""
    if value is None:
        return None
    if not isinstance(value, list):
        return []
    return _clean_ids(value)


def _within(
    requested: list[str] | None, ceiling: Sequence[str]
) -> tuple[list[str], tuple[str, ...]]:
    if requested is None:
        return list(ceiling), ()
    allowed = set(ceiling)
    kept = [i for i in requested if i in allowed]
    dropped = tuple(i for i in requested if i not in allowed and i != NO_KB_SELECTED_FILTER)
    return kept, dropped


def resolve_agent_filters(
    agent_knowledge: Sequence[object],
    requested_filters: dict[str, Any] | None,
    *,
    is_universal_agent: bool,
) -> AgentScope:
    """The turn's ``filters``: the requested ``apps``/``kb`` intersected with
    the agent's own sources of the same type. An absent or ``None`` bucket
    means all of the agent's sources of that type; an empty list means none.
    Other keys pass through, since they only narrow."""
    knowledge = [k for k in agent_knowledge or [] if isinstance(k, dict)]
    agent_apps = _clean_ids(_extract_knowledge_connector_ids(knowledge))
    agent_kbs = _clean_ids(_extract_kb_app_ids(knowledge))
    filters = {k: v for k, v in (requested_filters or {}).items() if k not in SERVER_SET_FILTER_KEYS}

    # A collection may arrive under ``apps`` like any other app; the buckets
    # below are typed, so it is moved to the one it is checked against.
    requested_apps = filters.get("apps")
    if isinstance(requested_apps, list):
        collections = [i for i in requested_apps if i in set(agent_kbs)]
        if collections:
            filters["apps"] = [i for i in requested_apps if i not in collections]
            filters["kb"] = list(dict.fromkeys([*(filters.get("kb") or []), *collections]))

    # A selection below app level is the whole scope of the turn: a bucket
    # that was not given means none of that kind, never all of them.
    if has_selection(filters):
        for bucket in ("apps", "kb"):
            if filters.get(bucket) is None:
                filters[bucket] = []

    if is_universal_agent:
        if filters.get("apps") is None:
            filters["apps"] = agent_apps
        if filters.get("kb") is None:
            filters["kb"] = agent_kbs
        return AgentScope(filters=filters)

    apps, dropped_apps = _within(_requested_ids(filters.get("apps")), agent_apps)
    kbs, dropped_kbs = _within(_requested_ids(filters.get("kb")), agent_kbs)

    source_ids = {*agent_apps, *agent_kbs}
    narrowed = {
        str(k.get("connectorId")).strip(): lists
        for k in knowledge
        if (lists := _narrowed_to(k, source_ids)) is not None
    }
    # An enabled source that is limited to some nodes is searched as those
    # nodes, which makes the turn a selection below app level.
    for key in _NARROWING_KEYS:
        enabled = [i for source in (*apps, *kbs) for i in narrowed.get(source, {}).get(key, [])]
        if enabled:
            filters[key] = _clean_ids([*(filters.get(key) or []), *enabled])
    filters["apps"] = [i for i in apps if i not in narrowed]
    filters["kb"] = [i for i in kbs if i not in narrowed]
    sources = {
        "apps": [i for i in (*agent_apps, *agent_kbs) if i not in narrowed],
        **{key: _clean_ids(i for lists in narrowed.values() for i in lists[key]) for key in _NARROWING_KEYS},
    }
    return AgentScope(
        filters=filters, dropped_app_ids=dropped_apps, dropped_kb_ids=dropped_kbs, sources=sources,
        unreadable_source_ids=tuple(i for i, lists in narrowed.items() if not any(lists.values())),
    )


async def admit_caller_project_collections(
    graph_provider: IGraphDBProvider,
    *,
    kb_ids: Iterable[str],
    caller_user_id: str,
    org_id: str,
    logger: Logger,
) -> list[str]:
    """The ids in ``kb_ids`` that are hidden collections of ``org_id`` on which
    the caller holds a role, in request order. Any lookup failure admits
    nothing."""
    candidates = list(dict.fromkeys(kb_ids))[:MAX_COLLECTION_CANDIDATES]
    if not candidates or not caller_user_id:
        return []
    try:
        caller = await get_caller_user(graph_provider, caller_user_id, org_id=org_id)
        caller_key = (caller or {}).get("_key") or (caller or {}).get("id")
        if not caller_key:
            return []
        rows = await graph_provider.get_nodes_by_field_in(
            CollectionNames.APPS.value, "id", candidates,
            return_fields=["id", "type", "isHidden", "orgId"],
        )
    except Exception:
        logger.warning(
            "Could not check collections %s for caller %s (org %s); none admitted",
            candidates, caller_user_id, org_id, exc_info=True,
        )
        return []

    hidden = {
        str(row.get("id") or row.get("_key"))
        for row in rows or []
        if row.get("type") == Connectors.KNOWLEDGE_BASE.value
        and row.get("isHidden") is True
        and row.get("orgId") == org_id
    }
    admitted: list[str] = []
    for kb_id in [k for k in candidates if k in hidden][:MAX_CALLER_COLLECTIONS]:
        try:
            if await graph_provider.get_user_kb_permission(kb_id, caller_key, org_id=org_id):
                admitted.append(kb_id)
        except Exception:
            logger.warning(
                "Permission check failed for collection %s (caller %s, org %s); not admitted",
                kb_id, caller_user_id, org_id, exc_info=True,
            )
    return admitted


PROJECT_FILES_LABEL = "Project files"


async def project_files_knowledge(
    graph_provider: IGraphDBProvider,
    *,
    kb_ids: Iterable[str],
    known_ids: Iterable[str],
    logger: Logger,
) -> list[dict[str, Any]]:
    """A knowledge entry for each hidden collection in the turn's ``kb``
    filter that ``known_ids`` does not already list: a project's own file
    collection, which Node adds to ``kb`` for every project chat.

    Hidden collections are left out of the user's listed collections, so
    without this the agent neither lists nor searches the files uploaded to
    the project (search scopes to the knowledge list). A lookup failure adds
    nothing.
    """
    known = set(known_ids)
    candidates = [
        k for k in dict.fromkeys(kb_ids)
        if k and k != NO_KB_SELECTED_FILTER and k not in known
    ][:MAX_COLLECTION_CANDIDATES]
    if not candidates:
        return []
    try:
        hidden = set(await graph_provider.get_hidden_app_ids(candidates))
    except Exception:
        logger.warning("Could not look up project file collections %s", candidates, exc_info=True)
        return []
    return [
        {
            "connectorId": kb_id,
            "name": PROJECT_FILES_LABEL,
            "displayName": PROJECT_FILES_LABEL,
            "type": Connectors.KNOWLEDGE_BASE.value,
            "filters": {},
            "filtersParsed": {"records": []},
            PROJECT_FILES_KEY: True,
        }
        for kb_id in candidates if kb_id in hidden
    ]


def _is_collection(entry: dict[str, Any]) -> bool:
    return str(entry.get("type") or "").strip().upper() == Connectors.KNOWLEDGE_BASE.value


def open_to_everyone(app: dict[str, Any]) -> bool:
    """Without a licence key, whether everyone in the org can already see all of this connector. A custom source is
    never licence-gated (``gated``), yet what is read in it is decided per item."""
    return not gated(app) and not is_custom_source_app(app)


async def service_account_knowledge(
    graph_provider: IGraphDBProvider,
    agent_knowledge: Sequence[object],
    user_id: str,
    org_id: str,
    logger: Logger,
    *,
    bound: bool,
    licensed: bool,
) -> list[dict[str, Any]]:
    """The part of a service-account agent's knowledge it may search.

    Anyone in the org runs such an agent on one identity, so it keeps only what
    is shared with the whole org: the org's team connectors, never a personal
    one, nor one whose access limit admits less than the whole org (the agent's
    creator passes a limit to the creator, its callers must not). Collections have no org-wide grant, so one is kept only when the agent
    runs as a bound service account, whose own grants then decide what of it is
    read. A failed connector lookup keeps no connector, and a source whose app
    could not be read is kept only if the lookup lists it as a team connector.
    Without a licence key, an unbound agent searches as its creator, so it keeps only the
    connectors everyone in the org can already see (``permission_sync_gate``). An unbound
    agent keeps no custom source, licensed or not: who may read there is decided item by item.
    """
    knowledge = [k for k in agent_knowledge or [] if isinstance(k, dict)]
    team: set[str] = set()
    if any(not _is_collection(k) for k in knowledge):
        instances = await fetch_user_connector_instances(graph_provider, user_id, org_id, logger)
        open_only = not bound and not licensed
        # Typed from the lookup, not the entry: an entry the graph could not resolve is typed UNKNOWN.
        team = {
            str(i.get("_key") or i.get("id"))
            for i in instances
            if isinstance(i, dict) and i.get("scope") == ConnectorScope.TEAM.value and not _is_collection(i)
            and i.get("accessLimit") in (None, AccessLimit.ORG.value)
            and not (open_only and not open_to_everyone(i))
            and not (not bound and is_custom_source_app(i))
        }
    kept = [
        k for k in knowledge
        if (bound if _is_collection(k) else str(k.get("connectorId") or "").strip() in team)
    ]
    if len(kept) < len(knowledge):
        logger.info(
            "Service-account agent: %d knowledge source(s) not shared with the org are not searched",
            len(knowledge) - len(kept),
        )
    return kept


async def hide_names_the_viewer_cannot_open(
    graph_provider: IGraphDBProvider,
    knowledge_lists: Iterable[Sequence[object]],
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
) -> set[str]:
    """Show, in place, the id instead of the name of every knowledge source whose connector is limited (``accessLimit``, which
    ``get_agent`` and ``get_all_agents`` carry on each source) and does not admit the viewer, as a source that cannot be resolved
    reads. The limit is weighed by the connector list a member gets (``apply_access_limit``), asked only when a source is limited.
    A failed lookup admits nothing, so it hides the name. The node titles saved in ``filters`` and ``filtersParsed`` are left out
    with it. An admin of the request's org sees every name, as on the connectors page. Returns the ids of the connectors hidden,
    so a caller leaves out what else would name them (a chat turn's connector configs)."""
    refused = await _refused_sources(graph_provider, knowledge_lists, user_id, org_id, is_admin=is_admin)
    for k in refused:
        k["name"] = k["displayName"] = k.get("connectorId")
        # The folder and file titles the agent builder saved go too; the ids that limit the search stay.
        for key in ("filters", "filtersParsed"):
            if key in k:
                k[key] = _without_titles(k[key])
    return {str(k.get("connectorId")) for k in refused}


async def hide_closed_own_collections(
    graph_provider: IGraphDBProvider, agents: Iterable[tuple[object, Sequence[object]]], user_key: str, org_id: str,
    logger: Logger,
) -> None:
    """Show, in place, the id instead of the name of every collection the viewer can no longer open in an agent they made
    themselves. ``agents``: each agent's ``createdBy`` with its knowledge. A failed lookup opens nothing, so it hides the
    name. An admin is asked too: the role alone opens no collection. The titles saved in ``filters`` stay: the viewer chose
    them, and a save would lose them. Agents made by others are left as they are."""
    mine = [
        k for created_by, knowledge in agents if user_key and created_by == user_key
        for k in knowledge or [] if isinstance(k, dict) and _is_collection(k)
    ]
    if not mine:
        return
    try:
        opens = {str(a.get("_key") or a.get("id")) for a in await graph_provider.get_gated_apps(user_key, org_id)}
    except Exception as e:
        error_class.log_failure(logger, "agent.route.failed", e, op="read_open_collections", include_error_text=False)
        opens = set()
    for k in mine:
        if str(k.get("connectorId") or "") not in opens:
            k["name"] = k["displayName"] = k.get("connectorId")


async def with_current_limits(graph_provider: IGraphDBProvider, knowledge: Sequence[object]) -> None:
    """Set, in place, each source's ``accessLimit`` to its connector's as it is now. A published version (and so an export
    of one) froze the limit its sources had then; a connector limited since must be weighed as it is. A connector that
    is gone is weighed as limited to its creator. A failed read raises, rather than reading as no limit."""
    for k in knowledge or []:
        if isinstance(k, dict) and k.get("connectorId"):
            app = await graph_provider.get_document(
                str(k["connectorId"]), CollectionNames.APPS.value, raise_on_error=True,
            )
            # A connector that is gone is weighed as limited, so its name becomes its id, as live get_agent names it.
            k["accessLimit"] = app.get("accessLimit") if app else AccessLimit.CREATOR.value


async def hide_limited_names(
    graph_provider: IGraphDBProvider,
    knowledge: list[dict[str, Any]],
    user_id: str,
    org_id: str,
    logger: Logger,
    *,
    is_admin: bool,
) -> set[str]:
    """For a turn's knowledge: each source's limit as it is now (``with_current_limits``; a published version froze
    an older one, or none), then ``hide_names_the_viewer_cannot_open``. A limit that cannot be read is weighed as
    limited to the creator, so the viewer's own connector list decides. Returns the hidden connector ids."""
    try:
        await with_current_limits(graph_provider, knowledge)
    except Exception as e:
        # Every source is weighed as limited.
        error_class.log_failure(logger, "agent.route.failed", e, op="read_connector_limits", include_error_text=False)
        for k in knowledge:
            if isinstance(k, dict) and k.get("connectorId"):
                k["accessLimit"] = AccessLimit.CREATOR.value
    return await hide_names_the_viewer_cannot_open(graph_provider, [knowledge], user_id, org_id, is_admin=is_admin)


async def _refused_sources(
    graph_provider: IGraphDBProvider, knowledge_lists: Iterable[Sequence[object]], user_id: str, org_id: str, *, is_admin: bool,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """The knowledge sources whose connector is limited, or is a custom source (its door), and does not admit the user; none
    for an admin. A failed lookup admits nothing, or with ``strict`` is a 503 (a save must not read an outage as a refusal)."""
    if is_admin:
        return []
    limited = [k for ks in knowledge_lists for k in ks or []
               if isinstance(k, dict) and (k.get("accessLimit") is not None or is_custom_source(k.get("type")))]
    if not limited:
        return []
    lookup = graph_provider.get_user_connector_instances(
        collection=CollectionNames.APPS.value, user_id=user_id, org_id=org_id, team_scope=ConnectorScope.TEAM.value,
        personal_scope=ConnectorScope.PERSONAL.value, apply_access_limit=True, raise_on_error=strict,
    )
    if strict:
        listed = await read_or_503(lookup) or []
    else:
        try:
            listed = await lookup or []
        except Exception:  # a failed lookup admits nothing
            listed = []
    opens = {str(d.get("_key") or d.get("id")) for d in listed if isinstance(d, dict)}
    return [k for k in limited if str(k.get("connectorId") or "") not in opens]


async def keep_hidden_titles(
    graph_provider: IGraphDBProvider,
    incoming: dict[str, dict[str, Any]],
    stored_knowledge: Sequence[object],
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
) -> None:
    """On an agent save, keep in ``incoming`` (``_parse_knowledge_sources``' output) the saved node titles of every source the
    limit refuses the editor: the editor was shown that source with its titles left out (``hide_names_the_viewer_cannot_open``),
    so their copy must not erase them. Their ids and choices stand; a node the source had saved keeps its stored title. When the
    stored ``filters`` cannot be read, the stored value is kept as it is. An admin, or an editor the limit admits, saves as sent. A
    connector list that cannot be read is a 503: read as a refusal, it would save the stored titles over the editor's."""
    stored = {str(k.get("connectorId")): k for k in stored_knowledge or [] if isinstance(k, dict) and k.get("connectorId")}
    touched = [stored[cid] for cid in incoming if cid in stored]
    for k in await _refused_sources(graph_provider, [touched], user_id, org_id, is_admin=is_admin, strict=True):
        cid = str(k["connectorId"])
        raw = k.get("filters")
        saved: object = raw if isinstance(raw, dict) else None
        if isinstance(raw, str):
            try:
                saved = json.loads(raw) if raw.strip() else {}
            except ValueError:
                saved = None
        elif raw is None:
            saved = {}
        if not isinstance(saved, dict):
            incoming[cid]["filters"] = raw  # unreadable: what is stored stays
            continue
        saved_nodes = saved.get("nodes")
        if not isinstance(saved_nodes, list):  # stored before nodes were checked: no titles to keep, the editor's choices stand
            continue
        titles = {n["id"]: n for n in saved_nodes if isinstance(n, dict) and isinstance(n.get("id"), str) and n.get("name")}
        if not titles:
            continue
        filters = incoming[cid]["filters"]
        nodes = [dict(n, name=titles[n["id"]]["name"]) if isinstance(n, dict) and n.get("id") in titles else n
                 for n in filters.get("nodes") or []]
        present = {n.get("id") for n in nodes if isinstance(n, dict)}
        chosen = [i for key in ("recordGroups", "records") for i in filters.get(key) or [] if isinstance(i, str)]
        nodes += [dict(titles[i]) for i in dict.fromkeys(chosen) if i in titles and i not in present]
        incoming[cid]["filters"] = {**filters, "nodes": nodes}


# One of the checks below: a graph, what it is asked about, then who asks.
KnowledgeCheck = Callable[..., Awaitable[Any]]


def _for_everybody(app: dict[str, Any]) -> bool:
    """A team connector without an access limit: everybody may be given it, but what is in it is open to each in part."""
    return app.get("scope") == ConnectorScope.TEAM.value and app.get("accessLimit") is None and not _is_collection(app)


async def sources_not_open_to(
    graph_provider: IGraphDBProvider,
    incoming: dict[str, dict[str, Any]],
    stored_knowledge: Sequence[object],
    user_id: str,
    user_key: str,
    org_id: str,
    *,
    is_admin: bool,
    needs_access: bool = False,
) -> tuple[list[str], list[str]]:
    """Of what a save adds to an agent, the source ids and the folder, record group and record ids that do not exist in the
    organization or that the caller cannot open; the two are never told apart. ``incoming`` is ``_parse_knowledge_sources``'
    output. What is already on the agent is left out: an editor can save an agent somebody else gave a source. A connector
    everyone may be given (team scope, no limit) only has to exist, connected or not; one that is being deleted no longer
    does, and with ``needs_access`` the caller must have access to it as well. A custom source also has to be in the
    caller's own connector list, whatever their role, because that list is where its door is. A failed read raises."""
    stored = [k for k in stored_knowledge or [] if isinstance(k, dict) and k.get("connectorId")]
    source_ids = {str(k["connectorId"]).strip() for k in stored} | set(incoming)
    on_agent = {str(k["connectorId"]).strip() for k in stored}
    kept_nodes = {i for k in stored for ids in (_narrowed_to(k, source_ids) or {}).values() for i in ids}
    added = [cid for cid in incoming if cid not in on_agent]
    nodes = list(dict.fromkeys(
        i for k in incoming.values() for ids in (_narrowed_to(k, source_ids) or {}).values() for i in ids
        if i not in kept_nodes
    ))
    apps = {
        str(a.get("_key") or a.get("id")): a
        for a in (await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True, app_ids=added) if added else [])
        if not is_app_deleting(a)
    }
    private = [
        cid for cid, a in apps.items()
        if (_is_collection(a) or a.get("scope") == ConnectorScope.PERSONAL.value) and a.get("createdBy") not in (user_id, user_key)
    ]
    # Every added id gets the same two lookups, whether it exists or not.
    rows = await read_or_503(graph_provider.get_user_connector_instances(
        collection=CollectionNames.APPS.value, user_id=user_id, org_id=org_id, team_scope=ConnectorScope.TEAM.value,
        personal_scope=ConnectorScope.PERSONAL.value, apply_access_limit=not is_admin, raise_on_error=True,
    )) or [] if added else []
    listed = {str(d.get("_key") or d.get("id")) for d in rows}
    # A connector that is not in the list may still be given out if nothing restricts it (a collection shared with the
    # caller is not in the list; check_access answers for it below). A limit restricts all but an administrator, a custom
    # source's door everybody.
    restricted = {
        cid for cid, a in apps.items()
        if cid not in listed and (is_custom_source(a.get("type")) or (not is_admin and a.get("accessLimit") is not None))
    }
    if needs_access:
        private += [cid for cid, a in apps.items() if _for_everybody(a)]
    asked = [*added, *nodes]
    opens = (await graph_provider.check_access(user_key, org_id, node_ids=asked)).node_ids if asked else frozenset()
    closed = restricted | {cid for cid in private if cid not in opens}
    return [cid for cid in added if cid not in apps or cid in closed], [i for i in nodes if i not in opens]


# Agents' keepers whose access to one connector is read at the same time.
_KEEPERS_AT_ONCE = 5


def is_team_connector(app: Mapping[str, Any]) -> bool:
    return app.get("scope") == ConnectorScope.TEAM.value and not _is_collection(app)


def hides_who_can_use(app: Mapping[str, Any]) -> bool:
    """Whether the connector is off in a way that no access check answers who could use it once it is on: they all go through
    the connector gate, which then admits nobody. Its grants and members can be read (``connector_uses``), but not who holds
    them through a team or a linked account. A team connector's access limit is read without the gate."""
    return is_only_off(app) and not is_team_connector(app)


class ConnectorChangedError(Exception):
    """The connector was written while its agents were weighed, so the access answers may not be about it as it is now."""


async def agents_that_can_use(
    graph_provider: IGraphDBProvider, connector_id: str, agents: Sequence[dict[str, Any]], org_id: str,
) -> list[dict[str, Any]]:
    """Of the agents that name a connector (``check_connector_in_use``), those whose keeper can use it: the one the agent
    belongs to, by their own access also when an admin (``sources_not_open_to``). A service agent searches what is shared with
    the whole organization (``service_account_knowledge``), or a collection its bound account can open: the account it has now
    or the one of any published version that names the collection, which a running chat or a schedule can still go by.
    Somebody who was removed or switched off is asked like anybody else. An agent in ``agents`` whose keeper has no user
    record counts; Neo4j and ArangoDB already leave such an agent out, as they know its organization from that record.
    A connector that is only turned off or signed out is weighed as if it were on; where that can't be told
    (``hides_who_can_use``) a person's agent counts whoever that is, and a service agent on a collection when it is bound to
    an account. While the connector is being deleted, or when its state can't be read, every agent counts. An agent that names
    the connector only in a published version is not in ``agents``. Raises ``ConnectorChangedError`` when the connector was
    written meanwhile, and what a failed read raises."""

    async def now() -> tuple[dict[str, Any] | None, str]:
        apps = await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True, app_ids=[connector_id])
        app = next((a for a in apps if str(a.get("_key") or a.get("id")) == connector_id), None)
        if app is None:
            return None, "unknown"
        return app, "on" if is_app_served(app) else "off" if is_only_off(app) else "unknown"

    def written(doc: dict[str, Any] | None) -> tuple[object, object]:
        return (doc or {}).get("status"), (doc or {}).get("updatedAtTimestamp")

    app, state = await now()
    # Below, a connector that is not listed or is being deleted would read as one no keeper can use.
    if app is None or state == "unknown":
        return list(agents)
    collection = _is_collection(app)
    # Nobody is let in while the limit is NONE, which a closed source has until its check or its resync is through.
    if is_team_connector(app) and app.get("accessLimit") in (None, AccessLimit.ORG.value, AccessLimit.NONE.value):
        return list(agents)
    hidden = hides_who_can_use(app)

    gate = asyncio.Semaphore(_KEEPERS_AT_ONCE)
    versions = AgentVersionStore(graph_provider)

    async def keepers_of(agent: dict[str, Any]) -> list[tuple[str, bool]]:
        """The id of who the agent belongs to, and whether it is an account's ``userId`` rather than a user key. Empty for a
        service agent that never searches this connector."""
        if not agent.get("isServiceAccount"):
            return [(str(agent.get("createdBy") or "").strip(), False)]
        if not collection:
            return []
        async with gate:
            published = await versions.history(org_id, agent["id"])
        accounts = (
            agent.get("serviceAccountUserId"),
            *(v.definition.get("serviceAccountUserId") for v in published
              if any(isinstance(k, dict) and str(k.get("connectorId") or "").strip() == connector_id
                     for k in v.definition.get("knowledge") or [])),
        )
        return [(account, True) for account in {str(a or "").strip() for a in accounts} if account]

    async def opens(who: str, *, is_account: bool) -> bool:
        if not who:
            return True
        async with gate:
            user = (
                await graph_provider.get_user_by_user_id(who, raise_on_error=True, org_id=org_id) if is_account
                else await graph_provider.get_document(who, CollectionNames.USERS.value, raise_on_error=True)
            )
            if not user or org_of(user) not in (None, org_id):
                return True
            user_id, user_key = str(user.get("userId") or ""), str(user.get("_key") or user.get("id") or "")
            if hidden or (app.get("createdBy") and app["createdBy"] in (user_id, user_key)):
                return True
            closed, _ = await sources_not_open_to(
                graph_provider, {connector_id: {}}, [], user_id, user_key, org_id, is_admin=False,
            )
            return not closed

    by_agent = await asyncio.gather(*(keepers_of(a) for a in agents))
    keepers = list(dict.fromkeys(k for ks in by_agent for k in ks))
    answers = await asyncio.gather(*(opens(who, is_account=is_account) for who, is_account in keepers))
    # Turned off or marked DELETING meanwhile, the answers above may be the gate's and not the keepers'. Another delete may
    # have cleared its mark again, so what the mark writes is compared too; a sync that wrote it only asks for another try.
    app_now, state_now = await now()
    if state_now != state or written(app_now) != written(app):
        raise ConnectorChangedError
    using = {k for k, can in zip(keepers, answers, strict=True) if can}
    return [a for a, ks in zip(agents, by_agent, strict=True) if using.intersection(ks)]


async def connector_uses(graph_provider: IGraphDBProvider, connector_id: str, agents: Sequence[dict[str, Any]]) -> object:
    """What ``agents_that_can_use`` goes by that somebody may change while it runs, to compare with ``==``: the agents that
    name the connector (``agents``), its limit, and who has a grant on it or is a member of it. Read without an access
    check, which admits nobody to a connector that is being deleted. Two changes are not in it: who is in a team, and which
    account of the source is linked to a person (``AUTHENTICATED_AS``). A failed read raises."""
    if not agents:
        return None
    apps = CollectionNames.APPS.value
    app = await graph_provider.get_document(connector_id, apps, raise_on_error=True) or {}
    given = {
        # Only who and how: a sync that is running keeps writing its times on the edges of the members.
        (kind, edge.get("_from") or f"{edge.get('from_collection')}/{edge.get('from_id')}", edge.get("type"), edge.get("role"))
        for kind in (CollectionNames.PERMISSION.value, CollectionNames.USER_APP_RELATION.value)
        for edge in await graph_provider.get_edges_to_node(f"{apps}/{connector_id}", kind, raise_on_error=True)
    }
    return (
        {(a.get("id"), a.get("createdBy"), bool(a.get("isServiceAccount")), a.get("serviceAccountUserId")) for a in agents},
        app.get("accessLimit"),
        given,
    )


def _other_filter_keys(entry: dict[str, Any]) -> dict[str, object]:
    """What a source's ``filters`` say besides its limit and the titles saved with it. Nothing reads these keys."""
    stored = entry.get("filters")
    if not (isinstance(stored, str) and stored.strip()):
        stored = entry.get("filtersParsed", stored)
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except ValueError:
            return {}
    return {k: v for k, v in stored.items() if v and k not in (*_NARROWING_KEYS, "nodes")} if isinstance(stored, dict) else {}


def _limit_changes(
    incoming: dict[str, dict[str, Any]], stored: Sequence[dict[str, Any]],
) -> tuple[set[str], dict[str, tuple[tuple[str, ...], ...]]]:
    """Of the sources the agent has and a save keeps: those it would search beyond their stored limit, and the limit of
    those that had none. A new limit is inside the stored one only when it lists some of the same ids, in the same list:
    another id is outside even if it lies under a stored folder, no limit is the widest, and a filter this version does
    not know must not change."""
    before, after = source_reach(stored), source_reach(incoming.values())
    others = {str(k["connectorId"]).strip(): _other_filter_keys(k) for k in stored}
    wider: set[str] = set()
    first_limit: dict[str, tuple[tuple[str, ...], ...]] = {}
    for cid, limit in after.items():
        if cid not in before:
            continue
        had = before[cid]
        if _other_filter_keys(incoming[cid]) != others[cid]:
            wider.add(cid)
        elif had is None:
            if limit is not None:
                first_limit[cid] = limit
        elif limit is None or any(not set(new) <= set(old) for new, old in zip(limit, had, strict=True)):
            wider.add(cid)
    return wider, first_limit


async def team_reach_grows(
    graph_provider: IGraphDBProvider,
    incoming: dict[str, dict[str, Any]],
    stored_knowledge: Sequence[object],
    org_id: str,
) -> bool:
    """Whether a save lets a service agent search more of a team connector without an access limit than its editor may
    decide: a limit widened or lifted, or such a connector added whole. Everybody may be given such a connector, but each
    person finds only their own items in it, and the agent finds its account's. Access to the connector is not access to
    every item, so it carries neither, also not once the connector was removed from the agent. One added with a limit is
    ``sources_not_open_to``'s to check, with ``needs_access``. A failed read raises."""
    stored = [k for k in stored_knowledge or [] if isinstance(k, dict) and k.get("connectorId")]
    wider, _ = _limit_changes(incoming, stored)
    on_agent = {str(k["connectorId"]).strip() for k in stored}
    whole = {cid for cid, limit in source_reach(incoming.values()).items() if limit is None and cid not in on_agent}
    grown = sorted(wider | whole)
    return bool(grown) and any(
        _for_everybody(a)
        for a in await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True, app_ids=grown)
    )


async def limits_widened_unseen(
    graph_provider: IGraphDBProvider,
    incoming: dict[str, dict[str, Any]],
    stored_knowledge: Sequence[object],
    user_id: str,
    user_key: str,
    org_id: str,
    *,
    is_admin: bool,
) -> list[str]:
    """The sources of a service agent that a save would let it search beyond their stored limit, and that the caller cannot
    open or that are gone; the two are never told apart. Such an agent searches with an access that is not the caller's.
    ``_limit_changes`` says what is wider. Under a source stored without a limit, a new limit must name nodes of that
    source that the caller can open. A source the agent does not have now is not counted; ``sources_not_open_to`` answers
    for those, and ``team_reach_grows`` for the team connectors everybody may be given.
    A failed read raises."""
    stored = [k for k in stored_knowledge or [] if isinstance(k, dict) and k.get("connectorId")]
    wider, first_limit = _limit_changes(incoming, stored)
    changed = [cid for cid in incoming if cid in wider or cid in first_limit]
    if not changed:
        return []
    closed, _ = await sources_not_open_to(
        graph_provider, {cid: {"connectorId": cid} for cid in changed}, [], user_id, user_key, org_id, is_admin=is_admin,
    )
    for cid in closed:
        if cid in first_limit and not await _are_open_nodes_of(graph_provider, cid, first_limit[cid], user_key, org_id):
            wider.add(cid)
    return [cid for cid in closed if cid in wider]


async def _are_open_nodes_of(
    graph_provider: IGraphDBProvider, source_id: str, limit: tuple[tuple[str, ...], ...], user_key: str, org_id: str,
) -> bool:
    """Whether every record group and record of ``limit`` is one of the source's that the caller can open."""
    asked = {i for ids in limit for i in ids}
    if not asked <= (await graph_provider.check_access(user_key, org_id, node_ids=sorted(asked))).node_ids:
        return False
    for collection, ids in zip((CollectionNames.RECORD_GROUPS, CollectionNames.RECORDS), limit, strict=True):
        found = await graph_provider.get_nodes_by_field_in(
            collection.value, "id", list(ids), return_fields=["id", "connectorId"], raise_on_error=True,
        ) if ids else []
        if {str(n.get("id")) for n in found if n.get("connectorId") == source_id} != set(ids):
            return False
    return True


async def hide_gone_nodes(
    graph_provider: IGraphDBProvider, knowledge_lists: Iterable[list[object]], org_id: str, logger: Logger,
) -> None:
    """Leave out, in place, the folders and files a source is limited to that are in the trash or no longer exist, and the
    record groups deleted at their source, with their saved titles. A source whose every node is gone is left out whole:
    shown with an empty limit, it would read as the whole source. Only the answer changes, never the saved agent, so a node
    restored from the trash comes back. When the nodes cannot be read, every source is shown as it is."""
    lists = [ks for ks in knowledge_lists if ks]
    limits = []
    for ks in lists:
        source_ids = {str(k.get("connectorId")).strip() for k in ks if isinstance(k, dict) and k.get("connectorId")}
        limits += [(k, limit) for k in ks if isinstance(k, dict) and (limit := _narrowed_to(k, source_ids))]
    record_ids = list(dict.fromkeys(i for _, limit in limits for i in limit["records"]))
    group_ids = list(dict.fromkeys(i for _, limit in limits for i in limit["recordGroups"]))
    if not record_ids and not group_ids:
        return
    try:
        live = await graph_provider.get_records_by_record_ids(record_ids, org_id, raise_on_error=True) if record_ids else []
        groups = await graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORD_GROUPS.value, "id", group_ids, raise_on_error=True,
        ) if group_ids else []
    except Exception as e:
        error_class.log_failure(logger, "agent.route.failed", e, op="read_scope_nodes", include_error_text=False)
        return
    live_ids = {str(r.get("id") or r.get("_key")) for r in live or [] if isinstance(r, dict)}
    # A record group that is not found is left in: older agents list their collection there.
    gone = {i for i in record_ids if i not in live_ids} | {
        str(g.get("id") or g.get("_key")) for g in groups or [] if isinstance(g, dict) and g.get("isDeletedAtSource") is True
    }
    if not gone:
        return
    changed = {id(k) for k, limit in limits if gone.intersection(limit["records"] + limit["recordGroups"])}
    for ks in lists:
        source_ids = {str(k.get("connectorId")).strip() for k in ks if isinstance(k, dict) and k.get("connectorId")}
        kept: list[object] = []
        for k in ks:
            if isinstance(k, dict) and id(k) in changed:
                for key in ("filters", "filtersParsed"):
                    if key in k:
                        k[key] = _without_ids(k[key], gone)
                if _narrowed_to(k, source_ids) is None:
                    continue
            kept.append(k)
        ks[:] = kept


async def keep_gone_nodes(
    graph_provider: IGraphDBProvider, incoming: dict[str, dict[str, Any]], stored_knowledge: Sequence[object], org_id: str,
) -> None:
    """On an agent save, put back into ``incoming`` (``_parse_knowledge_sources``' output) the saved nodes ``hide_gone_nodes``
    left out of the answer the editor was given: a record in the trash and a record group deleted at its source. The editor
    could not see them, so their copy does not remove them, and a node restored from the trash is still in the agent's scope.
    A source the answer left out whole comes back as saved, even on a save that sends no source: the editor cannot tell a
    clear from a save of an agent whose every source was hidden, and losing the scope is worse than keeping one that
    reaches only the trash until the purge removes it; a source the editor now uses whole stays whole. A record that no
    longer exists stays out: nothing brings it back. Nodes that cannot be read are a 503: read as gone, the save would drop them."""
    stored = [k for k in stored_knowledge or [] if isinstance(k, dict) and k.get("connectorId")]
    source_ids = {str(k.get("connectorId")).strip() for k in stored}
    limits = [(k, limit) for k in stored if (limit := _narrowed_to(k, source_ids))]
    record_ids = list(dict.fromkeys(i for _, limit in limits for i in limit["records"]))
    group_ids = list(dict.fromkeys(i for _, limit in limits for i in limit["recordGroups"]))
    if not record_ids and not group_ids:
        return
    records = await read_or_503(graph_provider.get_nodes_by_field_in(
        CollectionNames.RECORDS.value, "id", record_ids, raise_on_error=True,
    )) if record_ids else []
    groups = await read_or_503(graph_provider.get_nodes_by_field_in(
        CollectionNames.RECORD_GROUPS.value, "id", group_ids, raise_on_error=True,
    )) if group_ids else []
    hidden = {str(r.get("id") or r.get("_key")) for r in records or [] if isinstance(r, dict) and r.get("isDeleted") is True}
    hidden |= {str(g.get("id") or g.get("_key")) for g in groups or [] if isinstance(g, dict) and g.get("isDeletedAtSource") is True}
    live = {str(r.get("id") or r.get("_key")) for r in records or [] if isinstance(r, dict) and r.get("isDeleted") is not True}
    live |= {i for i in group_ids if i not in hidden}  # a group that is not found is left in, as hide_gone_nodes does
    for k, limit in limits:
        kept = {key: [i for i in limit[key] if i in hidden] for key in _NARROWING_KEYS}
        if not any(kept.values()):
            continue
        cid = str(k["connectorId"]).strip()
        saved: Any = k.get("filters")
        if not (isinstance(saved, str) and saved.strip()):
            saved = k.get("filtersParsed", saved)
        try:
            saved = json.loads(saved) if isinstance(saved, str) else saved
        except ValueError:
            saved = None
        saved = saved if isinstance(saved, dict) else {}
        saved_nodes = {str(n.get("id")).strip(): n for n in saved.get("nodes") or [] if isinstance(n, dict)}
        if cid not in incoming:
            if any(i in live for key in _NARROWING_KEYS for i in limit[key]):
                continue  # the editor saw this source and removed it
            incoming[cid] = {"connectorId": cid, "filters": copy.deepcopy(saved) or {key: list(ids) for key, ids in limit.items()}}
            continue
        filters = dict(incoming[cid].get("filters") or {})
        if not any(filters.get(key) for key in _NARROWING_KEYS):
            continue  # used whole: the hidden nodes are inside it
        for key, ids in kept.items():
            have = {str(i).strip() for i in filters.get(key) or []}
            filters[key] = [*(filters.get(key) or []), *(i for i in ids if i not in have)]
        if saved_nodes:
            present = {str(n.get("id")).strip() for n in filters.get("nodes") or [] if isinstance(n, dict)}
            filters["nodes"] = [*(filters.get("nodes") or []),
                                *(dict(saved_nodes[i]) for key in _NARROWING_KEYS for i in kept[key] if i in saved_nodes and i not in present)]
        incoming[cid]["filters"] = filters


def _without_ids(filters: object, gone: set[str]) -> object:
    """``filters`` without the ``gone`` ids in its limit and saved nodes, as a JSON string when it came as one."""
    parsed = filters
    if isinstance(filters, str):
        try:
            parsed = json.loads(filters)
        except ValueError:
            return filters
    if not isinstance(parsed, dict):
        return filters
    out = dict(parsed)
    for key in (*_NARROWING_KEYS, "nodes"):
        if isinstance(out.get(key), list):
            # Compared as read_source_limit reads them (stripped), so a padded id goes with the plain one.
            out[key] = [v for v in out[key] if str(v.get("id") if isinstance(v, dict) else v).strip() not in gone]
    return json.dumps(out) if isinstance(filters, str) else out


def _without_titles(filters: object, keep: AbstractSet[str] = frozenset()) -> object:
    """``filters`` with the ``name`` of each saved node (``nodes[].name``), but for the ids in ``keep``, left out, as a JSON string when it came as one. A
    value that is not such an object is returned as it is: an unreadable limit must stay unreadable, never become no limit."""
    parsed = filters
    if isinstance(filters, str):
        try:
            parsed = json.loads(filters)
        except ValueError:
            return filters
    if not isinstance(parsed, dict) or not isinstance(parsed.get("nodes"), list):
        return filters
    stripped = {**parsed, "nodes": [
        {f: v for f, v in n.items() if f != "name"}
        if isinstance(n, dict) and not (isinstance(n.get("id"), str) and n["id"] in keep) else n
        for n in parsed["nodes"]
    ]}
    return json.dumps(stripped) if isinstance(filters, str) else stripped


__all__ = [
    "MAX_CALLER_COLLECTIONS",
    "MAX_COLLECTION_CANDIDATES",
    "NO_KB_SELECTED_FILTER",
    "PROJECT_FILES_LABEL",
    "AgentScope",
    "UnreadableSourceLimitError",
    "admit_caller_project_collections",
    "hide_closed_own_collections",
    "hide_gone_nodes",
    "hide_names_the_viewer_cannot_open",
    "keep_gone_nodes",
    "keep_hidden_titles",
    "limits_widened_unseen",
    "project_files_knowledge",
    "read_source_limit",
    "resolve_agent_filters",
    "service_account_knowledge",
    "team_reach_grows",
]
