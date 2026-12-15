"""Watches the app's pods during a rolling update (kind_smoke.sh) and judges whether it stayed available.

    rollout_gap.py sample <namespace> <label-selector> <out.jsonl> <stop-file> [--interval S] [--settle S]
    rollout_gap.py check  <out.jsonl> [--min-samples N]

`sample` polls kubectl every INTERVAL seconds (default 2) and appends one JSON line per poll:
`{"t": epoch, "ready": n, "terminating": n, "restarts": {uid: restarts of the pipeshub-ai container}}`, or
`{"t": epoch, "err": "..."}` when kubectl failed or the selector matched nothing. A pod counts as Ready only when it
is not Terminating and its Ready condition is True. Sampling stops once the stop file exists and no app pod is
Terminating (or after SETTLE more seconds, so a stuck pod cannot hang the run).

When the settle cap is hit a `{"settle_cap": true}` row is written and `check` says so.

`check` exits 0 when the app always had a Ready pod and no app container restarted, 1 for a real finding (a sample with
no Ready pod, or a restart, of any pod seen, old ones included), and 2 when the run cannot be trusted: malformed
input, an errored poll, too few polls, or no Ready pod in the first poll.
"""

import argparse
import json
import os
import subprocess
import sys
import time

DEFAULT_INTERVAL = 2.0
DEFAULT_MIN_SAMPLES = 10
ERROR_POLLS_TO_STOP = 3
APP_CONTAINER = "pipeshub-ai"


def observe(namespace: str, selector: str) -> dict:
    """One poll. Anything that is not a clean answer with at least one pod is an error, never a zero."""
    now = int(time.time())
    try:
        out = subprocess.run(
            ["kubectl", "get", "pods", "-n", namespace, "-l", selector, "-o", "json"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
        items = json.loads(out)["items"]
    except Exception as exc:  # noqa: BLE001 - every failure is "unknown"
        return {"t": now, "err": str(exc)[:200]}
    if not items:
        return {"t": now, "err": "selector matched no pods"}
    ready = terminating = 0
    restarts = {}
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
    return {"t": now, "ready": ready, "terminating": terminating, "restarts": restarts}


def sample(namespace: str, selector: str, out: str, stop_file: str, interval: float, settle: float) -> int:
    stopped_at = None
    errors = 0
    with open(out, "w", encoding="utf-8") as handle:  # a fresh file: rows of an earlier run must not be judged
        while True:
            row = observe(namespace, selector)
            handle.write(json.dumps(row) + "\n")
            handle.flush()
            errors = errors + 1 if "err" in row else 0
            if os.path.exists(stop_file):
                stopped_at = stopped_at or time.time()
                # Polls that keep failing say nothing about Terminating pods; stop and let `check` call the run unobserved.
                if row.get("terminating") == 0 or errors >= ERROR_POLLS_TO_STOP:
                    return 0
                if time.time() - stopped_at >= settle:
                    handle.write(json.dumps({"t": int(time.time()), "settle_cap": True}) + "\n")
                    return 0
            time.sleep(interval)


def judge(rows: list, min_samples: int = DEFAULT_MIN_SAMPLES) -> tuple:
    """(exit code, message)."""
    capped = any(isinstance(r, dict) and r.get("settle_cap") for r in rows)
    rows = [r for r in rows if not (isinstance(r, dict) and r.get("settle_cap"))]
    code, message = _judge(rows, min_samples)
    if capped:
        message += "; a pod was still Terminating when sampling gave up (settle cap)"
    return code, message


def _judge(rows: list, min_samples: int) -> tuple:
    if len(rows) < min_samples:
        return 2, f"only {len(rows)} polls (need {min_samples}); the upgrade was not observed"
    for row in rows:
        if not isinstance(row, dict) or "t" not in row or ("err" not in row and "ready" not in row):
            return 2, f"malformed poll: {row!r}"
        if "err" in row:
            return 2, f"a poll failed at {row['t']}: {row['err']}"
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
    return 0, summary


def check(path: str, min_samples: int) -> int:
    rows = []
    try:
        with open(path, encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
    except (OSError, ValueError) as exc:
        print(f"rollout_gap: unreadable samples: {exc}", file=sys.stderr)
        return 2
    code, message = judge(rows, min_samples)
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
    args = parser.parse_args(argv[1:])
    if args.cmd == "sample":
        return sample(args.namespace, args.selector, args.out, args.stop_file, args.interval, args.settle)
    return check(args.samples, args.min_samples)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
