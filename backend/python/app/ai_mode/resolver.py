"""Which AI mode an org runs in now, and what that mode allows.

The mode is stored in the AI models document (``aiMode``) by Node's ``PUT /ai-mode``. The deployment's floor
(``PIPESHUB_AI_MODE``) replaces a stored or default cloud mode only; a stored Private mode, whichever it is, is kept.
Reading it can fail, and the answer decides whether a request may leave this network, so a failed read never falls
back toward the cloud:

1. the deployment's floor (``PIPESHUB_AI_MODE``), when it is a Private mode;
2. the last mode observed for the org, when it was Private and is still valid (no change was announced after its read
   started);
3. ``cloud``, only when the last observation was cloud, is still valid (no change was announced after its read
   started), is younger than 60 s, and the change subscription is known to be delivering when the read fails;
4. the strictest Private mode, when this process has ever seen the org Private;
5. otherwise ``AiModeUnavailable``: nothing is sent.

A change reaches every process within ``max_age`` of the cached read: 30 s while the change subscription delivers,
5 s while it is not known to (a store that does not notify, or a subscription that died).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from app import edition_services
from app.ai_mode.caps import EndpointCapsReader, NullCapsReader
from app.ai_mode.contract import (
    CLOUD,
    AiMode,
    Contract,
    env_deployment_floor,
    load_contract,
)
from app.ai_mode.errors import AiModeUnavailable, for_chat, for_indexing
from app.ai_mode.policy import ModePolicy, apply_overrides
from app.config.constants.service import config_node_constants

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

Source = Literal["stored", "env", "default", "lkg"]

MAX_AGE_WITH_CHANGE_FEED_S: Final = 30.0
MAX_AGE_WITHOUT_CHANGE_FEED_S: Final = 5.0
# How long a cloud observation may stand in for a failed read, and only with a delivering change subscription.
CLOUD_FALLBACK_MAX_AGE_S: Final = 60.0
# The change subscription counts as delivering when it delivered anything (a heartbeat at least) this recently.
CHANGE_FEED_LIVE_WITHIN_S: Final = 30.0
HEARTBEAT_EVERY_S: Final = 10.0
HEARTBEAT_TIMEOUT_S: Final = 0.5
_AI_MODELS_KEY: Final = config_node_constants.AI_MODELS.value
_CLEAR_ALL: Final = "__CLEAR_ALL__"


@dataclass(frozen=True)
class ResolvedMode:
    mode: AiMode
    policy: ModePolicy
    source: Source
    degraded: bool
    clamped_from: AiMode | None
    contract_version: int
    overrides: Mapping[str, Any]

    @property
    def private(self) -> bool:
        return self.policy.local_only


@dataclass(frozen=True)
class _Observation:
    mode: AiMode
    overrides: Mapping[str, Any]
    read_started: float
    # When the document it came from was read from the store: a cache hit is as old as that read.
    fetched_at: float


class AiModeResolver:
    """Resolves an org's mode for each request. One per process; cheap when the cached document is fresh."""

    def __init__(
        self,
        config: ConfigurationService,
        *,
        contract: Contract | None = None,
        caps: EndpointCapsReader | None = None,
        env_mode: AiMode | None | Literal["from_env"] = "from_env",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._contract = contract or load_contract()
        self._caps = caps or NullCapsReader()
        # An invalid PIPESHUB_AI_MODE raises here: a process that cannot know its floor does not start.
        self._env_mode: AiMode | None = env_deployment_floor() if env_mode == "from_env" else env_mode
        self._clock = clock
        # Touched by request coroutines on any event loop and by the config watch thread: never held across an await.
        self._lock = threading.Lock()
        self._observations: dict[str, _Observation] = {}
        self._ever_private: set[str] = set()
        # When the AI models document was last announced changed. One stamp for every org: the document is the
        # deployment's, and an edition whose documents are per org only invalidates more often than it must.
        self._invalidated_at = float("-inf")
        self._heartbeat_at = float("-inf")
        self._floor_logged: set[str] = set()
        config.add_change_listener(self._on_change)

    def _on_change(self, key: str) -> None:
        if key == _CLEAR_ALL or key == _AI_MODELS_KEY or key.endswith(_AI_MODELS_KEY):
            with self._lock:
                self._invalidated_at = self._clock()

    def _change_feed_live(self, now: float) -> bool:
        seen = self._config.change_feed_seen_at()
        return seen is not None and now - seen <= CHANGE_FEED_LIVE_WITHIN_S

    async def _heartbeat(self, now: float) -> None:
        if now - self._heartbeat_at < HEARTBEAT_EVERY_S:
            return
        self._heartbeat_at = now
        # Inline, so no task outlives the request; bounded, so a hung store costs one request at most this much.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._config.publish_change_heartbeat(), HEARTBEAT_TIMEOUT_S)

    async def resolve(self, org_id: str) -> ResolvedMode:
        started = self._clock()
        await self._heartbeat(started)
        live = self._change_feed_live(started)
        max_age = MAX_AGE_WITH_CHANGE_FEED_S if live else MAX_AGE_WITHOUT_CHANGE_FEED_S
        try:
            document = await edition_services.read_effective_ai_models(self._config, org_id, max_age_seconds=max_age)
        except Exception as exc:
            return self._fallback(org_id, exc)
        return await self._from_document(org_id, document, started, self._fetched_at(started, max_age))

    def _fetched_at(self, started: float, max_age: float) -> float:
        """When the document just read was read from the store. Unknown (a configuration service that does not say):
        as old as the cache allows, so a blocking Cloud send reads the mode again first (``last_private``)."""
        # shortcut: the deployment's one document; an edition that reads another per org reports this one's age.
        cached_at = getattr(self._config, "cached_at", None)
        stamp = cached_at(_AI_MODELS_KEY) if callable(cached_at) else None
        return min(started, stamp) if isinstance(stamp, (int, float)) else started - max_age

    async def resolve_for_chat(self, org_id: str) -> ResolvedMode:
        """``resolve`` for a chat or agent request: an undecidable mode raises what chat already answers (an outage
        with nothing sent, or a settings error an admin can fix), never ``AiModeUnavailable`` itself."""
        try:
            return await self.resolve(org_id)
        except AiModeUnavailable as exc:
            raise for_chat(exc) from exc

    async def resolve_for_indexing(self, org_id: str) -> ResolvedMode:
        """``resolve`` for indexing a record: an unreadable mode is retried with back-off, an unknown one fails the
        record with its reason."""
        try:
            return await self.resolve(org_id)
        except AiModeUnavailable as exc:
            raise for_indexing(exc) from exc

    def _stored(self, document: Mapping[str, Any] | None) -> tuple[AiMode, Mapping[str, Any]] | None:
        raw = (document or {}).get("aiMode")
        if raw is None:
            return None
        mode = raw.get("mode") if isinstance(raw, dict) else None
        if not self._contract.knows(mode):
            # Written by a newer release, or by hand: never read as cloud.
            raise AiModeUnavailable("unknown_mode")
        overrides = raw.get("overrides")
        return cast("AiMode", mode), overrides if isinstance(overrides, dict) else {}

    async def _from_document(
        self, org_id: str, document: Mapping[str, Any] | None, started: float, fetched_at: float
    ) -> ResolvedMode:
        stored = self._stored(document)
        source: Source
        if stored is None:
            mode, overrides = (self._env_mode or CLOUD), {}
            source = "env" if self._env_mode else "default"
        else:
            (mode, overrides), source = stored, "stored"
        if self._env_mode is not None and not self._contract.is_private(mode):
            if org_id not in self._floor_logged:
                self._floor_logged.add(org_id)
                logger.warning("ai_mode.env_floor_applied", extra={"org_id": org_id, "mode": self._env_mode})
            mode, overrides, source = self._env_mode, {}, "env"
        self._observe(org_id, mode, overrides, started, fetched_at)
        return await self._resolved(mode, overrides, source, degraded=False)

    def _observe(
        self, org_id: str, mode: AiMode, overrides: Mapping[str, Any], started: float, fetched_at: float
    ) -> None:
        with self._lock:
            if self._contract.is_private(mode):
                self._ever_private.add(org_id)
            if started <= self._invalidated_at:
                # The read began before the last announced change: what it saw may already be replaced.
                return
            previous = self._observations.get(org_id)
            if previous is None or started > previous.read_started:
                self._observations[org_id] = _Observation(mode, dict(overrides), started, fetched_at)

    def last_private(self, org_id: str) -> bool | None:
        """Whether the org's last read mode was Private, for code that cannot await a read; None once a change was
        announced after that read started, or its document is older than a cached document may be."""
        now = self._clock()
        with self._lock:
            observed = self._observations.get(org_id)
            if observed is None or observed.read_started <= self._invalidated_at:
                return None
        max_age = MAX_AGE_WITH_CHANGE_FEED_S if self._change_feed_live(now) else MAX_AGE_WITHOUT_CHANGE_FEED_S
        if now - observed.fetched_at > max_age:
            return None
        return self._contract.is_private(observed.mode)

    def _fallback(self, org_id: str, exc: Exception) -> ResolvedMode:
        if isinstance(exc, AiModeUnavailable):
            raise exc
        now = self._clock()
        with self._lock:
            observed = self._observations.get(org_id)
            valid = observed is not None and observed.read_started > self._invalidated_at
            ever_private = org_id in self._ever_private
        if self._env_mode is not None:
            return self._now(self._env_mode, {}, "env")
        if observed is not None and valid and self._contract.is_private(observed.mode):
            return self._now(observed.mode, observed.overrides, "lkg")
        if (
            observed is not None
            and valid
            # Judged now, when the read failed: a feed that died while the read was in flight no longer vouches.
            and self._change_feed_live(now)
            and now - observed.read_started <= CLOUD_FALLBACK_MAX_AGE_S
        ):
            return self._now(CLOUD, observed.overrides, "lkg")
        if ever_private:
            return self._now(self._contract.strictest, {}, "lkg")
        raise AiModeUnavailable("transient") from exc

    def _now(self, mode: AiMode, overrides: Mapping[str, Any], source: Source) -> ResolvedMode:
        """A degraded answer, built without the caps reader: the store is already failing."""
        policy, _ = apply_overrides(self._contract.policy(mode), overrides, self._contract)
        return ResolvedMode(mode, policy, source, True, None, self._contract.version, dict(overrides))

    async def _resolved(
        self, mode: AiMode, overrides: Mapping[str, Any], source: Source, *, degraded: bool
    ) -> ResolvedMode:
        clamped_from: AiMode | None = None
        if self._contract.is_private(mode):
            ceiling = await self._caps.max_private_mode()
            # Only ever down to a less demanding Private mode, never to cloud: with no local endpoint able to serve,
            # the answer stays Private, and a caller honouring it refuses the call rather than sending it elsewhere.
            if (
                ceiling is not None
                and self._contract.knows(ceiling)
                and self._contract.is_private(ceiling)
                and self._contract.strictness(ceiling) < self._contract.strictness(mode)
            ):
                clamped_from, mode = mode, ceiling
        policy, _ = apply_overrides(self._contract.policy(mode), overrides, self._contract)
        return ResolvedMode(mode, policy, source, degraded, clamped_from, self._contract.version, dict(overrides))
