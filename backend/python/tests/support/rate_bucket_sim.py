"""A bucket on a simulated clock, for the rate bucket's property and scenario tests. It drives ``rate_bucket_ops.step``
directly; the Lua text is held to the same behaviour by the differential test."""

from __future__ import annotations

import bisect
import inspect
import random
import sys
from dataclasses import dataclass, field
from types import ModuleType
from typing import TYPE_CHECKING

from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.rate_bucket import Reply, parse_reply

if TYPE_CHECKING:
    from collections.abc import Callable

START_US = 1_700_000_000_000_000
TARGET = 0.85


@dataclass
class SimBucket:
    state: ops.BucketState = field(default_factory=ops.BucketState)
    now: float = START_US
    rpm: int = 0
    tpm: int = 0
    member: str = "m1"
    calls: int = 0
    step_fn: Callable = ops.step

    def call(self, op: str, **kw: object) -> Reply:
        kw.setdefault("rpm", self.rpm)
        kw.setdefault("tpm", self.tpm)
        kw.setdefault("member", self.member)
        self.state, raw = self.step_fn(self.state, ops.args_of(op, **kw), None, self.now)
        self.calls += 1
        return parse_reply(raw)

    def advance_s(self, seconds: float) -> None:
        self.now += seconds * 1e6

    def admit_wait(self, cost_r: int = 0, cost_t: int = 0, **kw: object) -> tuple[float, Reply]:
        """ADMIT until it commits (BUSY retried after its hint, at least 50 ms). Returns the send time (µs) and the reply."""
        while True:
            reply = self.call("ADMIT", cost_r=cost_r, cost_t=cost_t, **kw)
            if reply.code == ops.OK:
                return self.now + reply.head[0], reply
            if reply.code == ops.BUSY:
                self.now += max(50_000, reply.head[0])
                continue
            raise AssertionError(f"unexpected reply {reply}")


def rate_per_s(limit_per_min: int) -> float:
    return limit_per_min * TARGET / 60


def window_max(sends: list[tuple[float, float]], width_s: float) -> float:
    """The most cost sent in any window of ``width_s`` seconds (windows start at a send)."""
    times = [t for t, _ in sends]
    prefix = [0.0]
    for _, c in sends:
        prefix.append(prefix[-1] + c)
    best = 0.0
    for i, t in enumerate(times):
        j = bisect.bisect_left(times, t + width_s * 1e6)
        best = max(best, prefix[j] - prefix[i])
    return best


def saturate(
    seed: int, *, rpm: int = 0, tpm: int = 0, duration_s: float = 600, max_cost_s: float = 3.0, one_per_request: bool = False,
) -> tuple[list[tuple[float, float]], SimBucket]:  # fmt: skip
    """One process offering more than the limit for ``duration_s``: costs are random up to ``max_cost_s`` seconds of the
    enforced rate. Returns (send time µs, cost units) per request, and the bucket."""
    rng = random.Random(seed)
    b = SimBucket(rpm=rpm, tpm=tpm)
    sends: list[tuple[float, float]] = []
    end = START_US + duration_s * 1e6
    rate = rate_per_s(tpm or rpm)
    while b.now < end:
        units = max(1, int(rng.uniform(0.05, max_cost_s) * rate)) if not one_per_request else 1
        send_at, _ = b.admit_wait(cost_r=1 if rpm and not tpm else 0, cost_t=units if tpm else 0)
        sends.append((send_at, float(units if tpm else 1)))
    return sends, b


def mutant(*edits: tuple[str, str]) -> ModuleType:
    """``rate_bucket_ops`` with the given source edits applied: a test-side broken variant (never a product seam). Each
    ``old`` must occur exactly once, so a refactor that moves the line fails the test instead of silently testing nothing."""
    src = inspect.getsource(ops)
    for old, new in edits:
        assert src.count(old) == 1, f"mutation target not found exactly once: {old!r}"
        src = src.replace(old, new)
    mod = ModuleType("rate_bucket_ops_mutant")
    mod.__dict__["__name__"] = "rate_bucket_ops_mutant"
    sys.modules[mod.__name__] = mod
    exec(compile(src, "<rate_bucket_ops mutant>", "exec"), mod.__dict__)
    return mod
