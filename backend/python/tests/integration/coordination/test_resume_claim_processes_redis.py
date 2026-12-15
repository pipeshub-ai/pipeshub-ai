"""The boot resume across real processes on a real Redis: kills, stalled event loops and renew errors.

``resume_pods.pod`` runs the real ``resume_sync_services`` in a spawned process. The oracle counts every sync start per
connector. Gates, over the worlds below (2-6 pods each, random start offsets, 3-12 connectors, lease 2 s):

* no faults, or only kills and renew errors: exactly one start per connector, except one named case: a pod killed after
  it started a connector and before it wrote the done marker leaves a lease that lapses, and a peer resumes the connector
  again (a crash between the start and the marker; a documented residual of the design, section 12 of the slice). That
  duplicate is accepted only when one of its starts is a direct start by a pod that was killed;
* a stalled event loop: no connector is ever left with zero starts. A duplicate is allowed there, and only there: a pod
  that passed its fence before another task blocked the loop starts its connector after the stall, while a peer, which
  took the lapsed lease meanwhile, starts it too (a stall of the process between the fence and the start).
"""
from __future__ import annotations

import multiprocessing as mp
import os
import random
import uuid

import pytest

from tests.integration.coordination import resume_pods
from tests.support.require_service import missing

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

_WORLDS = 4
_SEED = 20261214


def _redis() -> tuple[str, int]:
    url = os.environ.get("REDIS_RUNTIME_TEST_URL", "")
    if not url:
        missing("REDIS_RUNTIME_TEST_URL is not set")
    host, _, port = url.rpartition(":")
    return host, int(port)


def _world(rng: random.Random, faults: str) -> tuple[list[dict], list[str]]:
    ids = [f"p{uuid.uuid4().hex[:6]}" for _ in range(rng.randint(3, 10))]
    plans = []
    for p in range(rng.randint(2, 5)):
        plan = {"offset": rng.uniform(0, 2), "linger": 25.0, "renew_error_p": rng.choice([0, 0.3]) if faults not in ("none", "skew") else 0}
        if faults == "skew":
            plan["skew_ms"] = rng.choice([-5000, 5000])  # this pod's clock is that far from the others
        if faults in ("kills", "stalls") and p > 0 and rng.random() < 0.4:  # never kill every pod
            plan["kill_at"] = rng.randint(1, len(ids))
        if faults == "stalls" and rng.random() < 0.5:
            plan["stall_at"] = rng.randint(1, len(ids))
        plans.append(plan)
    return plans, ids


def _crash_before_marker(starts: list[str], killed: set[int], marked: frozenset[int] = frozenset()) -> bool:
    """Exactly the documented residual: two starts, one a direct start by a killed pod, the other by a different pod.

    A crash between the start and the marker leaves one lapsed lease, which one peer takes: one extra start. Any other
    shape (three starts, the same pod twice, the killed pod twice, a killed pod's published start) is not that. If the
    killed pod did write its marker for the connector, there was no crash before it, and a peer's later start is a
    real duplicate (``marked``: the pods that wrote the marker for this connector)."""
    if len(starts) != 2:
        return False
    parsed = [(int(s.split(":")[1]), s.split(":")[2]) for s in starts]
    crashed = [(pod, kind) for pod, kind in parsed if kind == "direct" and pod in killed]
    if len(crashed) != 1 or crashed[0][0] in marked:
        return False
    other = next(p for p in parsed if p != crashed[0])
    return other[0] != crashed[0][0]


def test_the_crash_before_the_marker_classification_is_exact() -> None:
    assert _crash_before_marker(["c:1:direct", "c:2:published"], {1})
    assert _crash_before_marker(["c:1:direct", "c:2:direct"], {1})
    assert not _crash_before_marker(["c:1:direct", "c:2:direct"], {3})  # two live pods started it: a real duplicate
    assert not _crash_before_marker(["c:1:published", "c:2:direct"], {1})  # the killed pod only published
    assert not _crash_before_marker(["c:1:direct", "c:2:direct"], set())  # no kill, no excuse
    # the widened cases: more than one extra start, or both starts by one pod
    assert not _crash_before_marker(["c:1:direct", "c:2:direct", "c:3:published"], {1})
    assert not _crash_before_marker(["c:1:direct", "c:2:published", "c:2:published"], {1})
    assert not _crash_before_marker(["c:1:direct", "c:1:direct"], {1})
    assert not _crash_before_marker(["c:1:direct", "c:2:direct", "c:2:published", "c:3:direct"], {1})
    assert not _crash_before_marker(["c:1:direct", "c:2:direct"], {1, 2})  # both killed: two crashes, not one
    assert not _crash_before_marker(["c:1:direct"], {1})
    assert not _crash_before_marker(["c:1:direct", "c:1:published"], {1})  # the killed pod's own second start
    # ordering: the killed pod wrote its marker, so a live peer starting it afterwards is a real duplicate
    assert not _crash_before_marker(["c:1:direct", "c:2:published"], {1}, frozenset({1}))
    assert _crash_before_marker(["c:1:direct", "c:2:published"], {1}, frozenset({2}))


# The three legs take 434 s together: they run nightly and can be run by name, so the pull request run of the
# coordination job stays inside its 30 minute budget (the in-process test of the same boot covers each change there).
@pytest.mark.resume_gate
@pytest.mark.parametrize("faults", ["none", "skew", "kills", "stalls"])
def test_a_rollout_resumes_every_connector_and_only_stalls_can_duplicate(faults: str) -> None:
    import redis

    host, port = _redis()
    oracle = redis.Redis(host=host, port=port, decode_responses=True)
    rng = random.Random(f"{_SEED}-{faults}")
    ctx = mp.get_context("spawn")
    for w in range(_WORLDS):
        world = f"it-resume-{uuid.uuid4().hex[:8]}"
        plans, ids = _world(rng, faults)
        procs = [
            ctx.Process(target=resume_pods.pod, args=(p, port, port, world, ids, _SEED + w, plans[p]))
            for p in range(len(plans))
        ]
        try:
            for pr in procs:
                pr.start()
            for pr in procs:
                pr.join(120)
                if pr.is_alive():
                    pr.kill()
            starts = oracle.lrange(f"{world}:starts", 0, -1)
            per = {i: [s for s in starts if s.startswith(i + ":")] for i in ids}
            assert not [i for i, s in per.items() if not s], f"connectors with no start: {per}"
            if faults != "stalls":
                killed = {int(e.split(":")[1]) for e in oracle.lrange(f"{world}:events", 0, -1) if e.startswith("kill:")}
                duplicated = {i: s for i, s in per.items() if len(s) > 1}
                events = oracle.lrange(f"{world}:events", 0, -1)
                marked = {i: frozenset(int(e.split(":")[2]) for e in events if e.startswith(f"marker:{i}:")) for i in duplicated}
                unexplained = {i: s for i, s in duplicated.items() if not _crash_before_marker(s, killed, marked[i])}
                assert not unexplained, f"duplicate starts: {per} (killed pods {sorted(killed)})"
        finally:
            oracle.delete(f"{world}:starts", f"{world}:events")
