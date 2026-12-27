"""Watches the app's pods during a rolling update (kind_smoke.sh) and judges whether it stayed available.

    rollout_gap.py sample <namespace> <label-selector> <out.jsonl> <stop-file> [--interval S] [--settle S]
    rollout_gap.py check  <out.jsonl> [--min-samples N]

`sample` polls kubectl every INTERVAL seconds (default 2) and appends one JSON line per poll:
`{"t": epoch, "ready": n, "terminating": n, "restarts": {uid: restarts of the pipeshub-ai container}}`, or
`{"t": epoch, "err": "..."}` when kubectl failed or the selector matched nothing. A pod counts as Ready only when it
is not Terminating and its Ready condition is True. Sampling stops once the stop file exists and no app pod is
Terminating (or after SETTLE more seconds, so a stuck pod cannot hang the run).

When the settle cap is hit a `{"settle_cap": true}` row is written and `check` says so.

`snapshot` records the window start and per-pod restart counts; `window-check` (given the samples file, so pods deleted mid-rollout still count) fails (1) on an Evicted event or
an OOMKilled container inside that window, and returns 2 when it cannot tell.

`check` exits 0 when every poll saw a Ready app pod and no app container restarted (a sampled guarantee: an outage
shorter than the widest poll gap, reported in the pass message, is not ruled out), 1 for a real finding (a sample with
no Ready pod, or a restart, of any pod seen, old ones included), and 2 when the run cannot be trusted: malformed
input, an errored poll, too few polls, or no Ready pod in the first poll.
"""

import argparse
from datetime import datetime, timezone
import json
import math
import os
import subprocess
import sys
import time

DEFAULT_INTERVAL = 2.0
DEFAULT_MIN_SAMPLES = 10
# How long one poll's reads may take before the poll counts as failed: the app pods (selector), then every pod of the
# namespace (for OOMs).
SELECTOR_TIMEOUT_S = 30
NAMESPACE_TIMEOUT_S = 15
# A poll's t is when its selector read answered, so the gap between two polls is the time the app went unobserved. Longest
# gap a run may have and still be judged: the interval, then the next poll's namespace read and selector read, each
# answering just inside its timeout, so a slow but healthy API server does not fail the run (a read that times out is an
# error row, and the run is unobserved). A longer gap could hold an outage that began and ended between two observations.
# kind_smoke.sh passes the same bound for the interval it samples at.
DEFAULT_MAX_GAP = DEFAULT_INTERVAL + NAMESPACE_TIMEOUT_S + SELECTOR_TIMEOUT_S
ERROR_POLLS_TO_STOP = 3
APP_CONTAINER = "pipeshub-ai"


def observe(namespace: str, selector: str) -> dict:
    """One poll. Anything that is not a clean answer with at least one pod is an error, never a zero.

    The namespace read comes first, so ``t`` is taken when the selector read answered: the row says what the app's pods
    were at ``t``, and the gap between two rows is the time the app went unobserved."""
    try:
        # Every pod of the namespace for OOMs (a store pod OOMKilled and replaced mid-rollout is gone before the window check).
        everyone = _kubectl_json(namespace, "pods", timeout=NAMESPACE_TIMEOUT_S)["items"]
    except Exception as exc:  # noqa: BLE001 - every failure is "unknown"
        return {"t": int(time.time()), "err": str(exc)[:200]}
    try:
        out = subprocess.run(
            ["kubectl", "get", "pods", "-n", namespace, "-l", selector, "-o", "json"],
            capture_output=True, text=True, timeout=SELECTOR_TIMEOUT_S, check=True,
        ).stdout
        now = int(time.time())
        items = json.loads(out)["items"]
    except Exception as exc:  # noqa: BLE001
        return {"t": int(time.time()), "err": str(exc)[:200]}
    if not items:
        return {"t": now, "err": "selector matched no pods"}
    ready = terminating = 0
    restarts = {}
    ooms = {}
    for pod in items:
        statuses = pod.get("status", {}).get("containerStatuses", [])
        if statuses and not pod["metadata"].get("deletionTimestamp") and not any(c.get("name") == APP_CONTAINER for c in statuses):
            return {"t": now, "err": f"no container named {APP_CONTAINER} in pod {pod['metadata'].get('name')}"}
        meta, status = pod["metadata"], pod.get("status", {})
        if meta.get("deletionTimestamp"):
            terminating += 1
        elif any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions", [])):
            ready += 1
        for container in status.get("containerStatuses", []):
            if container.get("name") == APP_CONTAINER:
                restarts[meta["uid"]] = container.get("restartCount", 0)
    for pod in everyone:
        meta = pod["metadata"]
        for container in _all_statuses(pod.get("status", {})):
            # Every container, init containers included (model-cache): one that was OOMKilled and recovered leaves no trace once its pod is gone.
            for term in (container.get("lastState", {}).get("terminated"), container.get("state", {}).get("terminated")):
                if term and term.get("reason") == "OOMKilled":
                    ooms[f"{meta['uid']}/{container['name']}"] = {
                        "pod": meta.get("name"), "container": container["name"], "uid": meta["uid"],
                        "restartCount": container.get("restartCount", 0), "finishedAt": term.get("finishedAt")}
    return {"t": now, "ready": ready, "terminating": terminating, "restarts": restarts, "ooms": ooms}


def sample(namespace: str, selector: str, out: str, stop_file: str, interval: float, settle: float) -> int:
    stopped_at = None
    errors = 0
    with open(out, "w", encoding="utf-8") as handle:  # a fresh file: rows of an earlier run must not be judged
        while True:
            # Only a poll that began after the rollout ended may end sampling: one that began earlier can answer with
            # what was true before the rollout's last change, as long before as its reads took.
            began_after_stop = os.path.exists(stop_file)
            row = observe(namespace, selector)
            handle.write(json.dumps(row) + "\n")
            handle.flush()
            errors = errors + 1 if "err" in row else 0
            if os.path.exists(stop_file):
                stopped_at = stopped_at or time.time()
                # Polls that keep failing say nothing about Terminating pods; stop and let `check` call the run unobserved.
                if (began_after_stop and row.get("terminating") == 0) or errors >= ERROR_POLLS_TO_STOP:
                    return 0
                if time.time() - stopped_at >= settle:
                    handle.write(json.dumps({"t": int(time.time()), "settle_cap": True}) + "\n")
                    return 0
            time.sleep(interval)


def _when(text) -> "datetime":
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def _kubectl_json(namespace: str, *args: str, timeout: float = 60) -> dict:
    out = subprocess.run(["kubectl", "get", *args, "-n", namespace, "-o", "json"],
                         capture_output=True, text=True, timeout=timeout, check=True).stdout
    return json.loads(out)


def snapshot(namespace: str, out: str) -> int:
    """The moment the rollout window opens, and each container's restart count by pod UID, for `window-check`."""
    try:
        pods = _kubectl_json(namespace, "pods")["items"]
    except Exception as exc:  # noqa: BLE001
        print(f"rollout_gap: cannot snapshot pods: {exc}", file=sys.stderr)
        return 2
    state = {
        "start": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pods": {p["metadata"]["uid"]: {c["name"]: c.get("restartCount", 0) for c in _all_statuses(p.get("status", {}))}
                 for p in pods},
    }
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    return 0


def _all_statuses(status: dict) -> list:
    """The pod's container statuses, init containers first: an init container can be OOMKilled too."""
    return status.get("initContainerStatuses", []) + status.get("containerStatuses", [])


def window_findings(state: dict, events: list, pods: list) -> list:
    """What went wrong inside the window: an Evicted event at or after the start, or an OOMKilled container whose
    termination is in the window, whose restart count grew in it, or that belongs to a pod created in it. History from
    before the window (an install-time OOM that recovered, an old eviction) is not a finding."""
    start = _when(state["start"])
    found = []
    for event in events:
        if event.get("reason") != "Evicted":
            continue
        stamp = event.get("lastTimestamp") or event.get("eventTime") or event.get("metadata", {}).get("creationTimestamp")
        if stamp is None or _when(stamp) >= start:
            found.append(f"eviction of {event.get('involvedObject', {}).get('name')}")
    for pod in pods:
        uid, name = pod["metadata"]["uid"], pod["metadata"].get("name")
        before = state["pods"].get(uid)
        for status in _all_statuses(pod.get("status", {})):
            terminated = [t for t in (status.get("lastState", {}).get("terminated"), status.get("state", {}).get("terminated"))
                          if t and t.get("reason") == "OOMKilled"]
            if not terminated:
                continue
            grew = before is not None and status.get("restartCount", 0) > before.get(status["name"], 0)
            in_window = any(t.get("finishedAt") is None or _when(t["finishedAt"]) >= start for t in terminated)
            if before is None or grew or in_window:
                found.append(f"OOMKilled {status['name']} in {name}")
    return found


def observed_oom_pods(rows: list) -> list:
    """Pods rebuilt from the OOM terminations the sampler saw, so a pod deleted mid-rollout still counts."""
    seen = {}
    for row in rows:
        for key, oom in (row.get("ooms") or {}).items() if isinstance(row, dict) else []:
            seen[key] = oom
    return [{"metadata": {"uid": o["uid"], "name": o.get("pod")}, "status": {"containerStatuses": [{
        "name": o["container"], "restartCount": o.get("restartCount", 0),
        "lastState": {"terminated": {"reason": "OOMKilled", "finishedAt": o.get("finishedAt")}}}]}} for o in seen.values()]


def window_check(namespace: str, path: str, samples: str = "") -> int:
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        events = _kubectl_json(namespace, "events")["items"]
        pods = _kubectl_json(namespace, "pods")["items"]
        if samples:
            with open(samples, encoding="utf-8") as handle:
                pods = pods + observed_oom_pods([json.loads(line) for line in handle if line.strip()])
        found = window_findings(state, events, pods)
    except Exception as exc:  # noqa: BLE001
        print(f"rollout_gap: cannot check the window: {exc}", file=sys.stderr)
        return 2
    for item in found:
        print(f"rollout_gap: {item} during the rollout", file=sys.stderr)
    return 1 if found else 0


def judge(rows: list, min_samples: int = DEFAULT_MIN_SAMPLES, max_gap: float = DEFAULT_MAX_GAP) -> tuple:
    """(exit code, message)."""
    capped = any(isinstance(r, dict) and r.get("settle_cap") for r in rows)
    rows = [r for r in rows if not (isinstance(r, dict) and r.get("settle_cap"))]
    code, message = _judge(rows, min_samples, max_gap)
    if capped:
        message += "; a pod was still Terminating when sampling gave up (settle cap)"
    return code, message


def _valid_poll(row) -> bool:
    """A poll row has a numeric t, non-negative integer ready and terminating, and a restarts mapping of integers."""
    def count(v):
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0
    t = row.get("t") if isinstance(row, dict) else None
    # A boolean is an int to isinstance, and NaN or infinity would slip past every gap comparison.
    if not isinstance(t, (int, float)) or isinstance(t, bool):
        return False
    try:
        if not math.isfinite(t):
            return False
    except OverflowError:   # a JSON integer too large for a float
        return False
    if "err" in row:
        return isinstance(row["err"], str)
    restarts = row.get("restarts")
    return (count(row.get("ready")) and count(row.get("terminating")) and isinstance(restarts, dict)
            and all(isinstance(k, str) and count(v) for k, v in restarts.items()))


def _judge(rows: list, min_samples: int, max_gap: float = DEFAULT_MAX_GAP) -> tuple:
    if len(rows) < max(min_samples, 1):   # no poll at all is never "observed", whatever --min-samples says
        return 2, f"only {len(rows)} polls (need {min_samples}); the upgrade was not observed"
    for row in rows:
        if not _valid_poll(row):
            return 2, f"malformed poll: {row!r}"
        if "err" in row:
            return 2, f"a poll failed at {row['t']}: {row['err']}"
    gaps = [(b["t"] - a["t"], a["t"]) for a, b in zip(rows, rows[1:])]
    # A negative gap (the wall clock stepped back) or a NaN one hides the real interval; `not g >= 0` catches both.
    backward = [t for g, t in gaps if not g >= 0]
    if backward:
        return 2, f"poll times go backward (or are not numbers) after {backward[0]}; the run was not observed"
    wide = [(g, t) for g, t in gaps if g > max_gap]
    if wide:
        g, t = max(wide)
        return 2, f"polls {g:g} s apart after {t} (more than {max_gap:g} s); an outage could hide between them, so the run was not observed"
    if rows[0]["ready"] < 1:
        return 2, "no Ready app pod in the first poll; nothing was serving to keep available"
    bad = [r["t"] for r in rows if r["ready"] < 1]
    baseline = dict(rows[0]["restarts"])
    worst = {}
    for row in rows:
        for uid, count in row["restarts"].items():
            worst[uid] = max(worst.get(uid, 0), count)
    restarted = {uid: n for uid, n in worst.items() if n > baseline.get(uid, 0)}
    low = min(r["ready"] for r in rows)
    summary = f"{len(rows)} polls, min Ready app pods {low}, {len(bad)} with none, {len(restarted)} pods restarted"
    if bad:
        return 1, f"{summary}; no Ready app pod from {bad[0]} to {bad[-1]} ({bad[-1] - bad[0]}s+)"
    if restarted:
        return 1, f"{summary}; the app container restarted: {restarted}"
    widest = max((g for g, _ in gaps), default=0)
    # A sampled guarantee: every poll saw a Ready pod; an outage shorter than the widest gap could still fall between two.
    return 0, f"{summary}; a Ready app pod at every poll, widest poll gap {widest:g} s (shorter outages are not ruled out)"


def check(path: str, min_samples: int, max_gap: float = DEFAULT_MAX_GAP) -> int:
    rows = []
    try:
        with open(path, encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
    except (OSError, ValueError) as exc:
        print(f"rollout_gap: unreadable samples: {exc}", file=sys.stderr)
        return 2
    code, message = judge(rows, min_samples, max_gap)
    print(f"rollout_gap: {message}", file=sys.stderr if code else sys.stdout)
    return code


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample")
    s.add_argument("namespace"), s.add_argument("selector"), s.add_argument("out"), s.add_argument("stop_file")
    s.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    s.add_argument("--settle", type=float, default=300)
    c = sub.add_parser("check")
    c.add_argument("samples")
    c.add_argument("--min-samples", type=int, default=DEFAULT_MIN_SAMPLES)
    c.add_argument("--max-gap", type=float, default=DEFAULT_MAX_GAP)
    n = sub.add_parser("snapshot")
    n.add_argument("namespace"), n.add_argument("out")
    w = sub.add_parser("window-check")
    w.add_argument("namespace"), w.add_argument("snapshot"), w.add_argument("samples", nargs="?", default="")
    args = parser.parse_args(argv[1:])
    if args.cmd == "sample":
        return sample(args.namespace, args.selector, args.out, args.stop_file, args.interval, args.settle)
    if args.cmd == "snapshot":
        return snapshot(args.namespace, args.out)
    if args.cmd == "window-check":
        return window_check(args.namespace, args.snapshot, args.samples)
    return check(args.samples, args.min_samples, args.max_gap)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
