"""Whoever looks at a dashboard, and what they may count: read once for an answer, and the same for all of its tiles.

A ``Viewer`` is made in two ways only, from a request's checked token or from the state of a run, and neither takes
anything a caller wrote. What cannot be read leaves ``context`` empty: such a viewer counts nothing, and is told that
their access could not be read, not that there is nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from app.agents.actions.knowledge_graph.ops.entity_filters import (
    load_entity_access_context,
)
from app.agents.actions.knowledge_graph.ops.scope import derive_scope
from app.agents.agent_loop.knowledge_graph_policy import (
    RECORD_QUERY_PROVIDER_METHOD,
    KnowledgeGraphPolicy,
    decide_knowledge_graph_policy,
    knowledge_graph_policy_in,
)
from app.core.org_context import bound_org_id
from app.modules.dashboards import availability
from app.modules.dashboards.contract import lost_a_key, query_conditions
from app.modules.dashboards.generated.enums import TIME_ZONES
from app.modules.dashboards.words import UnknownTimeZone
from app.modules.demo_data.access import excluded_demo_connector_ids
from app.modules.demo_data.chat import EXCLUDED_APP_IDS_STATE_KEY
from app.modules.retrieval.record_query.relative_time import TimeAnchor
from app.modules.retrieval.selection_scope import (
    allowed_filters,
    limits_rows,
    names_below_apps,
    prepare_turn_scope,
)
from app.modules.retrieval.turn_filters import turn_window
from app.utils import clock
from app.utils.error_class import log_failure
from app.utils.record_access import knowledge_user_id_of

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.modules.dashboards.result import Unsupported
    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

_MINT: Final = object()


class NoPerson(PermissionError):
    """Nobody to count for: no person, or a run that reads with an account that is not the person's."""


class NoSource(PermissionError):
    """A run that may read none of the company's knowledge. It is refused, never counted: its limits hold nothing, and
    limits that hold nothing read as no limit at all."""


def reads_a_source(state: Mapping[str, Any]) -> bool:
    """Whether a chat or agent run has any knowledge to read, as the knowledge tools ask it before they read. The one place
    that decides it for a dashboard: for the offer, and again for each count. A state that does not say has none, and so has
    an agent whose sources name none, also when the person picks a folder for the turn: a bound that lists nothing admits
    nothing."""
    if not state.get("has_knowledge") or not all(any(bound.values()) for bound in allowed_filters(state.get("filters"))):
        return False
    return not state.get("agent_knowledge") or limits_rows(state.get("filters")) or not derive_scope(state).is_empty()  # type: ignore[arg-type]


@dataclass(frozen=True)
class Viewer:
    org_id: str
    user_id: str
    graph: IGraphDBProvider
    config_service: Any
    # Each None when it could not be read; without a context nothing is counted.
    policy: KnowledgeGraphPolicy | None
    context: EntityAccessContext | None
    # The one reading of the clock for the whole answer, and the zone "today" is read in where a dashboard names none.
    now_ms: int
    zone: str
    # Why no tile can be counted at all.
    unsupported: Unsupported | None
    # Whether something beside the person's own access limits what is counted: a connected app's limit, a run's sources.
    narrowed: bool
    in_run: bool
    # The run keeps to dates the person chose for it; what is counted here does not.
    dated: bool
    _mint: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint is not _MINT:
            raise TypeError("a Viewer is built only by of_request() or of_run()")

    @classmethod
    async def of_request(
        cls, *, org_id: str, user_id: str, connection_limit: Mapping[str, list[str]] | None, graph: IGraphDBProvider,
        config_service: Any, zone: str,  # noqa: ANN401
    ) -> Viewer:
        """For the person a request's token was issued to. ``connection_limit`` is what the token itself is limited to."""
        if not org_id or not user_id:
            raise NoPerson("a dashboard is counted for a person")
        now_ms, zone = clock.now_ms(), _known(zone)
        policy, context, unsupported = None, None, None
        try:
            state: dict[str, Any] = {
                "org_id": org_id, "user_id": user_id, "graph_provider": graph, "config_service": config_service,
                "filters": {},
            }
            policy = await decide_knowledge_graph_policy(state)
            if (unsupported := _cannot(policy, graph)) is None and names_below_apps(connection_limit):
                # A count over some folders would have to say which: such a limit is refused, never ignored.
                unsupported = "limited_to_folders"
            if unsupported is None:
                state["filters"] = await prepare_turn_scope(
                    graph, user_id, org_id, {}, connection_sources=connection_limit, require_vector_ready=False)
                # An unreadable setting stops the answer: counting switched-off sample data would be a wrong number.
                state[EXCLUDED_APP_IDS_STATE_KEY] = await excluded_demo_connector_ids(
                    graph, config_service, org_id, user_id, raise_on_error=True)
                context = (await load_entity_access_context(state)).reading_by_record()
        except Exception as exc:
            log_failure(logger, "dashboards.access_unread", exc, include_error_text=False)
        return cls(org_id, user_id, graph, config_service, policy, context, now_ms, zone, unsupported,
                   narrowed=connection_limit is not None, in_run=False, dated=False, _mint=_MINT)

    @classmethod
    async def of_run(cls, state: Mapping[str, Any]) -> Viewer:
        """For the person a chat or agent run answers, with everything that limits that run."""
        org_id, user_id = bound_org_id() or "", str(state.get("user_id") or "")
        if not org_id or not user_id:
            raise NoPerson("a dashboard is counted for a person")
        if state.get("service_agent") or state.get("is_service_account") or knowledge_user_id_of(state) != user_id:
            raise NoPerson("this run reads with an account of its own")
        if not reads_a_source(state):
            raise NoSource("this run has no source of knowledge")
        now_ms = TimeAnchor.current(current_time=state.get("current_time")).now_ms
        zone = _known(str(state.get("timezone") or "UTC"))
        graph, policy, context = state["graph_provider"], knowledge_graph_policy_in(state), None
        if (unsupported := _cannot(policy, graph)) is None:
            try:
                context = (await load_entity_access_context(state)).reading_by_record()  # type: ignore[arg-type]
                if context.org_id != org_id:
                    raise NoPerson("this run is of another organization")
            except NoPerson:
                raise
            except Exception as exc:
                log_failure(logger, "dashboards.access_unread", exc, include_error_text=False)
        narrowed = not derive_scope(state).is_empty() or (context is not None and bool(context.row_scopes))  # type: ignore[arg-type]
        return cls(org_id, user_id, graph, state.get("config_service"), policy, context, now_ms, zone, unsupported,
                   narrowed=narrowed, in_run=True, dated=turn_window(state) is not None, _mint=_MINT)

    def cannot(self, tile: Mapping[str, Any], query: Mapping[str, Any]) -> Unsupported | None:
        """Why this answer cannot count ``tile``, for anyone in the same position; None when it can."""
        if self.unsupported is not None or self.policy is None:
            return self.unsupported
        if lost_a_key(query):
            return "needs_repair"
        people = "person_role" in tile.get("group_by", {}) or any("person" in c for c in query_conditions(query))
        return "people_not_allowed" if people and not self.policy.people_and_companies else None


def _cannot(policy: KnowledgeGraphPolicy, graph: IGraphDBProvider) -> Unsupported | None:
    if not availability.DASHBOARDS_AVAILABLE:
        return "switched_off"
    if not graph.serves(RECORD_QUERY_PROVIDER_METHOD):
        return "store_cannot_answer"
    return None if policy.record_query else "switched_off"


def _known(zone: str) -> str:
    if zone not in TIME_ZONES:
        raise UnknownTimeZone("unknown time zone")
    return zone


__all__ = ["NoPerson", "NoSource", "Viewer", "reads_a_source"]
