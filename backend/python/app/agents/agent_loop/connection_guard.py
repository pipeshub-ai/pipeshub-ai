"""Which connection of an app a write goes to, when that could be another than the person expects.

A run loads one connection of an app: the first one signed in. When that sign-in lapses or is ended, the next run
loads another one, under the same tool names, so a write could reach the wrong site with nobody seeing it. A write
asks first, on a card that names its connection, when another connection of the app has a sign-in record of this
person (lapsed or not, the organization's or their own), or when it is not the connection used last: in this
conversation, else by this person at all.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.agents import toolset_store
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from app.agents.agent_loop.context import AgentContext

logger = logging.getLogger(__name__)

_GUARDS = "_connection_guards"
# Set on a run that a schedule or trigger started.
UNATTENDED_RUN = "_unattended_run"
# Set on a run another run started. It is not told whether a schedule started that one.
CHILD_RUN = "_child_run"
# A record is read only to ask one more time, so it need not outlive a long-idle conversation.
_TTL_SECONDS = 90 * 24 * 3600
# A record still in use is written again after this long, so that it does not end while it is relied on.
_RENEW_SECONDS = 24 * 3600


def _normalized(name: str) -> str:
    return name.lower().replace(" ", "").replace("_", "")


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
    # A helper's run: it may work for a chat or for a schedule, so any record that differs counts.
    helper: bool = False

    @property
    def changed(self) -> bool:
        if self.helper:
            return any(known is not None and known != self.instance_id for known in self.last.values())
        known = self.last.get("conversation") or self.last.get("person") or self.last.get("schedules")
        return known is not None and known != self.instance_id

    @property
    def must_ask(self) -> bool:
        return self.another or self.changed


def _scopes(context: "AgentContext") -> dict[str, str]:
    owner = context.credential_owner or context.user_id
    # A turn nobody started by hand keeps a record of its own: what the person approved in a chat since must not
    # move where their schedules write.
    if context.schedule_firing_id or context.tool_state.get(UNATTENDED_RUN):
        return {"schedules": f"schedules-{owner}"} if owner else {}
    scopes = {"person": f"owner-{owner}"} if owner else {}
    if context.conversation_id:
        scopes["conversation"] = f"conversation-{context.conversation_id}-{owner}"
    if context.tool_state.get(CHILD_RUN) and owner:
        # Read only: and a record of the helpers' own, which an approval in a chat does not move, for the schedule
        # that writes through helpers alone.
        scopes["schedules"] = f"schedules-{owner}"
        scopes["helpers"] = f"helpers-{owner}"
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


async def connection_guard(context: "AgentContext", app_name: str, instance_id: str) -> ConnectionGuard:
    """The guard of ``instance_id``, read once per run."""
    app = _normalized(app_name)
    guards: dict[tuple[str, str], ConnectionGuard] = context.tool_state.setdefault(_GUARDS, {})
    guard = guards.get((app, instance_id))
    if guard is not None:
        return guard
    another = await _another_sign_in(context, app, instance_id)
    guard = ConnectionGuard(instance_id, app, another, helper=bool(context.tool_state.get(CHILD_RUN)))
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


async def used(context: "AgentContext", guard: ConnectionGuard, *, write: bool) -> None:
    """Records the connection a call ran on. A read only fills an empty record: it shows nobody which connection it
    used, so it must not make a later write to that connection go unasked. A write (asked about where it had to be)
    replaces it."""
    for name, scope in _scopes(context).items():
        # What a helper does must not move where the schedules write: it may be a chat's.
        if name == "schedules" and guard.helper:
            continue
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
