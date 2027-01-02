"""Which connection of an app a write goes to, when that could be another than the person expects.

A run loads one connection of an app: the first one signed in. When that sign-in lapses or is ended, the next run
loads another one, under the same tool names, so a write could reach the wrong site with nobody seeing it. A write
asks first, on a card that names its connection, when another connection of the app has a sign-in record of this
person (lapsed or not, the organization's or their own), or when it is not the connection used last: in this
conversation, else by this person at all.

A run a schedule fired compares with that schedule alone: it writes through the connection the schedule holds for the
app and no other. While the schedule holds none, its next write asks, and the schedule keeps the answer.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from app.agents import toolset_store
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from app.agents.agent_loop.context import AgentContext

logger = logging.getLogger(__name__)

_GUARDS = "_connection_guards"
# A `ScheduleConnections`, set on a durable run a schedule may have started: its own, or that of the run it works for.
SCHEDULE_CONNECTIONS = "_schedule_connections"
# Why a write of a scheduled run is refused.
CHANGED = "connection_changed"
UNREAD = "connection_unread"
# A record is read only to ask one more time, so it need not outlive a long-idle conversation.
_TTL_SECONDS = 90 * 24 * 3600
# A record still in use is written again after this long, so that it does not end while it is relied on.
_RENEW_SECONDS = 24 * 3600


def _normalized(name: str) -> str:
    return name.lower().replace(" ", "").replace("_", "")


class ScheduleConnections(Protocol):
    """The connections the schedule behind a run writes through, by app."""

    async def read(self) -> dict[str, str] | None:
        """None for a run no schedule started."""
        ...

    async def keep(self, app: str, instance_id: str) -> str:
        """Keeps ``instance_id`` unless the schedule already holds one; answers the one it holds."""
        ...


USED_DIRECTORY = "/services/agents/connections-used/"  # the Node API's org erase removes it by org


def _used_path(org_id: str, scope: str, app: str) -> str:
    # Under a prefix the query service may write on the PostgreSQL store too (``platform.kv_may``).
    return f"{USED_DIRECTORY}{org_id}/{scope}/{app}"


@dataclass
class ConnectionGuard:
    """One app's connection in one run."""

    instance_id: str
    app: str
    # Another connection of the app has a sign-in record, or whether one has cannot be told.
    another: bool
    # The connections used last, by scope (``_scopes``); None where there is no record.
    last: dict[str, str | None] = field(default_factory=dict)
    # When each record was written, epoch seconds.
    written: dict[str, float] = field(default_factory=dict)
    # Set for a run a schedule fired. ``kept`` is the schedule's connection of the app, None while it holds none.
    schedule: ScheduleConnections | None = None
    kept: str | None = None
    unread: bool = False

    @property
    def refusal(self) -> str | None:
        """Why no write may run on this connection, asked or not."""
        if self.unread:
            return UNREAD
        return CHANGED if self.kept is not None and self.kept != self.instance_id else None

    @property
    def changed(self) -> bool:
        known = self.last.get("conversation") or self.last.get("person")
        return known is not None and known != self.instance_id

    @property
    def must_ask(self) -> bool:
        if self.schedule is not None:
            return self.kept is None
        return self.another or self.changed


def _scopes(context: "AgentContext") -> dict[str, str]:
    owner = context.credential_owner or context.user_id
    scopes = {"person": f"owner-{owner}"} if owner else {}
    if context.conversation_id:
        scopes["conversation"] = f"conversation-{context.conversation_id}-{owner}"
    return scopes


async def _another_sign_in(context: "AgentContext", app: str, instance_id: str) -> bool:
    """Whether another connection of the app has a sign-in record. A store that cannot answer counts as one."""
    from app.agents.agent_loop.instance_creator import configured_name_matches
    from app.api.routes.toolsets import _get_user_auth_path, _load_toolset_instances

    config = context.config_service
    owner = context.credential_owner or context.user_id
    try:
        instances = list(await _load_toolset_instances(context.org_id, config))
        instances += await toolset_store.load_user_instances(config, context.org_id, owner)
        for instance in instances:
            other = str(instance.get("_id") or "")
            kind = _normalized(str(instance.get("toolsetType") or ""))
            if not other or other == instance_id:
                continue
            if not (configured_name_matches(app, kind) or configured_name_matches(kind, app)):
                continue
            if await config.get_config(_get_user_auth_path(other, owner), default=None, raise_on_error=True) is not None:
                return True
    except Exception as e:
        log_failure(logger, "connection_guard.unread", e, include_error_text=False)
        return True
    return False


def _schedule_of(context: "AgentContext") -> ScheduleConnections | None:
    found = context.tool_state.get(SCHEDULE_CONNECTIONS)
    if found is not None:
        return found
    firing = context.tool_state.get("schedule_firing")
    if isinstance(firing, dict) and firing.get("scheduleId"):
        from app.agents.agent_loop.schedule_connections import (
            ClassicScheduleConnections,
        )

        return ClassicScheduleConnections(firing.get("connections"))
    return None


async def connection_guard(context: "AgentContext", app_name: str, instance_id: str) -> ConnectionGuard:
    """The guard of ``instance_id``, read once per run."""
    app = _normalized(app_name)
    guards: dict[tuple[str, str], ConnectionGuard] = context.tool_state.setdefault(_GUARDS, {})
    guard = guards.get((app, instance_id))
    if guard is not None:
        return guard
    guard = ConnectionGuard(instance_id, app, another=False)
    schedule = _schedule_of(context)
    if schedule is not None:
        try:
            held = await schedule.read()
        except Exception as e:
            log_failure(logger, "connection_guard.unread", e, include_error_text=False)
            guard.schedule, guard.unread = schedule, True
            guards[(app, instance_id)] = guard
            return guard
        if held is not None:
            guard.schedule, guard.kept = schedule, held.get(app)
            guards[(app, instance_id)] = guard
            return guard
    guard.another = await _another_sign_in(context, app, instance_id)
    for name, scope in _scopes(context).items():
        try:
            record = await context.config_service.get_config(
                _used_path(context.org_id, scope, app), default=None, raise_on_error=True, use_cache=False
            )
        except Exception as e:
            log_failure(logger, "connection_guard.unread", e, include_error_text=False)
            guard.another = True
            continue
        found = record if isinstance(record, dict) else {}
        guard.last[name] = str(found["instanceId"]) if found.get("instanceId") else None
        written = found.get("at")
        guard.written[name] = float(written) if isinstance(written, (int, float)) else 0.0
    guards[(app, instance_id)] = guard
    return guard


def made_with(context: "AgentContext") -> dict[str, str]:
    """By app, the connections a schedule made in this run writes through: those it loaded that nothing makes doubtful.
    For any other app the schedule's first write asks."""
    guards: dict[tuple[str, str], ConnectionGuard] = context.tool_state.get(_GUARDS, {})
    return {g.app: g.instance_id for g in guards.values() if g.schedule is None and not g.must_ask}


async def used(context: "AgentContext", guard: ConnectionGuard, *, write: bool) -> bool:
    """Records the connection a call is about to run on; False when the call may not run on it after all.

    A read only fills an empty record: it shows nobody which connection it used, so it must not make a later write to
    that connection go unasked. A write (asked about where it had to be) replaces it. A scheduled run's write is kept
    on its schedule, and nowhere else."""
    if guard.schedule is not None:
        if not write or guard.kept is not None or guard.unread:
            return True
        try:
            guard.kept = await guard.schedule.keep(guard.app, guard.instance_id)
        except Exception as e:
            # Not kept: the schedule's next write asks again.
            log_failure(logger, "connection_guard.unsaved", e, include_error_text=False)
        return guard.refusal is None
    for name, scope in _scopes(context).items():
        last: Any = guard.last.get(name)
        now = time.time()
        if last == guard.instance_id:
            if now - guard.written.get(name, 0.0) < _RENEW_SECONDS:
                continue
        elif last is not None and not write:
            continue
        guard.last[name] = guard.instance_id
        guard.written[name] = now
        try:
            saved = await context.config_service.set_config(
                _used_path(context.org_id, scope, guard.app), {"instanceId": guard.instance_id, "at": int(now)},
                ttl_seconds=_TTL_SECONDS, keep_in_cache=False, raise_on_error=True,
            )
            if not saved:
                logger.warning("connection_guard.unsaved")
        except Exception as e:
            log_failure(logger, "connection_guard.unsaved", e, include_error_text=False)
    return True
