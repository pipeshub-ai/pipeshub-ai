"""The layout autotuner: after each memory report, observe the collections, decide one step, apply it.

A level-triggered reconciler: it holds no plan, so a restart resumes from what the store reports. The interval
between rebuilds is kept by a ``RebuildGate``, shared by every process when it is backed by the configuration
store. Design: docs/deployment/vector-storage-autotune.md.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import replace
from typing import TYPE_CHECKING

from app.services.vector_db.const.const import (
    PAYLOAD_KEYWORD_INDEXES,
    WRITE_PATH_PAYLOAD_INDEX_FIELDS,
)
from app.services.vector_db.layout_autotune.model import Decision, LayoutSnapshot, Rung
from app.services.vector_db.layout_autotune.planner import plan_next_step
from app.services.vector_db.layout_autotune.port import LayoutTunable
from app.services.vector_db.layout_autotune.rebuild_gate import (
    LocalRebuildGate,
    RebuildGate,
)
from app.services.vector_db.layout_autotune.settings import AutotuneSettings, Mode
from app.services.vector_db.models import MemoryTier, VectorDBMemoryReport
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Callable

EVENT = "vector_storage.autotune.decision"
# Qdrant's measured base includes the optimizer's build memory, which comes and goes with ingest (256 to 672 MiB
# within minutes on a 500k-point store). Tiers are planned from the lowest base of this window, so a busy hour does
# not rewrite the collection down and an idle one back up.
BASE_WINDOW_S = 24 * 3600


class LayoutAutotuner:
    """Called with every memory report (``memory_guardrail.run_memory_guardrail`` observers)."""

    def __init__(
        self,
        logger: logging.Logger,
        *,
        settings: Callable[[], AutotuneSettings] | None = None,
        rebuild_gate: RebuildGate | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._logger = logger
        self._settings = settings or (lambda: AutotuneSettings.from_env(logger))
        self._gate = rebuild_gate or LocalRebuildGate(clock)
        self._last_reason: str | None = None
        self._clock = clock
        self._bases: deque[tuple[float, int]] = deque()

    async def __call__(self, report: VectorDBMemoryReport, provider: object) -> Decision | None:
        settings = self._settings()
        if settings.mode == Mode.OFF or not isinstance(provider, LayoutTunable):
            return None
        try:
            planning, swing = self._low_water(report)
            decision = await self._decide(planning, provider, settings, swing)
            applied = decision.acts and settings.mode == Mode.AUTO
            # Another pod may have planned the same step a moment ago; only the claim's winner rebuilds.
            # A move to a lighter tier is not rate-limited; only moves that add memory take the interval's claim.
            if (applied and decision.rung is not None and decision.rung.rebuilds and not decision.rung.lighter
                    and not await self._gate.claim(settings.min_interval_s)):
                decision = Decision("waiting_interval", collection=decision.collection, skipped=decision.skipped)
                applied = False
            if applied:
                await self._apply(decision, provider)
            self._log(decision, report, settings, applied=applied, planning_base_bytes=planning.base_bytes,
                      base_swing_bytes=swing)
            return decision
        except Exception as exc:
            log_failure(self._logger, EVENT, exc, level=logging.WARNING, include_error_text=False)
            return None

    def _low_water(self, report: VectorDBMemoryReport) -> tuple[VectorDBMemoryReport, int]:
        """``report`` with the lowest base seen over ``BASE_WINDOW_S`` (the first report seeds it), and how far the
        base swung above that low over the window."""
        now = self._clock()
        self._bases.append((now, report.base_bytes))
        while self._bases[0][0] < now - BASE_WINDOW_S:
            self._bases.popleft()
        low = min(base for _, base in self._bases)
        swing = max(base for _, base in self._bases) - low
        return (report if low == report.base_bytes else replace(report, base_bytes=low)), swing

    async def _decide(
        self, report: VectorDBMemoryReport, provider: LayoutTunable, settings: AutotuneSettings, base_swing_bytes: int
    ) -> Decision:
        snapshots: list[LayoutSnapshot] = []
        running: dict[str, bool | None] = {}
        # Every report is read, not only a short one: a cold working set that would fit is moved into memory too.
        observe = (settings.mode != Mode.OFF and not settings.operator_owned and settings.memory_limit_set
                   and bool(report.available_bytes))
        names = [fp.name for fp in sorted(report.collections, key=lambda fp: fp.index_bytes, reverse=True)]
        for name in names if observe else ():
            snapshot = await provider.layout_snapshot(name)
            if snapshot is None:
                continue
            snapshots.append(snapshot)
            running[name] = await provider.layout_rebuild_running(name)
        since = await self._gate.seconds_since_last_rebuild() if observe else None
        return plan_next_step(report=report, snapshots=snapshots, settings=settings,
                              rebuild_running=running, seconds_since_last_rebuild=since,
                              base_swing_bytes=base_swing_bytes)

    async def _apply(self, decision: Decision, provider: LayoutTunable) -> None:
        spec, collection = decision.rung, decision.collection
        if spec is None or collection is None:
            return
        if spec.rung == Rung.COLD_WRITE_INDEXES:
            # Only the write-path indexes the collection has and that are still warm: moving one it lacks would make the
            # store build it, and one already cold needs nothing.
            snapshot = await provider.layout_snapshot(collection)
            warm = (WRITE_PATH_PAYLOAD_INDEX_FIELDS & snapshot.indexed_payload_fields) - snapshot.cold_payload_indexes \
                if snapshot is not None else frozenset()
            fields = {name: schema for name, schema in PAYLOAD_KEYWORD_INDEXES if name in warm}
            if fields:
                await provider.set_payload_index_tier(collection, fields, MemoryTier.COLD)
            return
        if spec.target_quantization is None:
            return
        await provider.set_dense_quantization(collection, spec.target_quantization, spec.hnsw_memory)

    def _log(
        self, decision: Decision, report: VectorDBMemoryReport, settings: AutotuneSettings, *, applied: bool,
        planning_base_bytes: int,
        base_swing_bytes: int,
    ) -> None:
        changed = decision.reason != self._last_reason
        self._last_reason = decision.reason
        quiet = not decision.acts and not changed
        level = logging.DEBUG if quiet else (logging.WARNING if decision.reason == "exhausted" else logging.INFO)
        target = decision.rung.target_quantization if decision.rung else None
        log_event(
            self._logger, EVENT, level=level,
            reason=decision.reason,
            rung=decision.rung.rung.value if decision.rung else None,
            tier=decision.tier.value if decision.tier else None,
            projected_bytes_per_million_points=decision.projected_bytes_per_million_points,
            target_quantization=target.encoding if target else None,
            target_memory=target.memory.value if target and target.memory else None,
            hnsw_memory=decision.rung.hnsw_memory.value if decision.rung and decision.rung.hnsw_memory else None,
            hint=decision.hint,
            collection=decision.collection,
            applied=applied,
            mode=settings.mode.value,
            status=report.status,
            needed_bytes=report.needed_bytes,
            available_bytes=report.available_bytes,
            base_bytes=report.base_bytes,
            planning_base_bytes=planning_base_bytes,
            base_swing_bytes=base_swing_bytes,
            skipped=",".join(decision.skipped) or None,
        )
