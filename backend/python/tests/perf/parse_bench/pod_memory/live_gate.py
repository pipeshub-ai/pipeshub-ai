"""Live gates for the parse pod's memory guard, run against a real parsing pod over HTTP.

Two steps, so the kill counters can be read between them by whoever runs the pod:

    live_gate.py run   --url URL --corpus DIR --out results.jsonl [--token-env VAR] [--concurrency 1] [--rounds 1]
                       [--max-wait 900] [--health-url URL] [--docling-url URL]
    live_gate.py judge --results results.jsonl --profile P --oom-before N --oom-after N
                       --restarts-before N --restarts-after N [--start-id-before S --start-id-after S]

``run`` posts every file to ``/api/v1/parse`` (waiting out each 429 for its ``Retry-After``, up to ``--max-wait``), and after
each file records the pod's ``/health`` ``pod_memory`` section (the settled reading, ``persistently_full``). ``judge`` reads
the container cgroup's ``oom_kill`` count before and after (``memory.events``), the container ``restartCount`` and Docling's
``/health`` ``start_id``: ``OOMKilled`` alone does not see a kill the process monitor repairs, and a restarted container
resets ``oom_kill`` to 0, so a restart or a new ``start_id`` fails every profile. Exit 0 on pass.

Profiles: ``one-at-a-time-below-minimum`` (every answer 200, 429 ``pod_memory`` or 422 ``POD_MEMORY_TOO_SMALL``),
``every-file-200`` (a pod that holds the corpus: every file 200; a one-at-a-time run at a limit above the guard's refusals),
``at-minimum`` (every file 200 and no 422), ``concurrent`` (no 5xx, no connection error, every file 200 within ``--max-wait``),
``tiny-1536`` (a pod too small for PDFs and DOCX: those files answer 422 with ``details.user_reason``, everything else 200),
``control`` (the guard-off run: passes by reporting whether a kill was reproduced; it never fails on one).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

ALLOWED = {200, 429, 422}
PROFILES = ("one-at-a-time-below-minimum", "every-file-200", "at-minimum", "concurrent", "tiny-1536", "control")
MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
TERMINAL_KINDS = {"pdf", "docx"}
MEMORY_TOO_SMALL = "POD_MEMORY_TOO_SMALL"


def _pod_memory(client: httpx.Client, health_url: str | None) -> dict | None:
    if not health_url:
        return None
    try:
        body = client.get(f"{health_url.rstrip('/')}/health", timeout=10).json()
    except (httpx.HTTPError, ValueError):
        return None
    section = body.get("pod_memory") or {}
    return {k: section.get(k) for k in ("settled_bytes", "floor_bytes", "used_bytes", "limit_bytes", "persistently_full", "undersized", "mode")}


def post_one(client: httpx.Client, url: str, path: Path, token: str | None, max_wait: float, sleep=time.sleep, clock=time.monotonic) -> dict:
    ext = path.suffix.lstrip(".").lower()
    mime = MIME.get(ext, "application/octet-stream")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    start = clock()
    tries = 0
    reasons: list[str] = []
    while True:
        tries += 1
        try:
            response = client.post(
                f"{url}/api/v1/parse", headers=headers,
                files={"file": (path.name, path.read_bytes(), mime)},
                data={"mime_type": mime, "extension": ext, "provider": "default"},
            )
        except httpx.HTTPError as exc:
            return {"file": path.name, "kind": ext, "status": None, "error": type(exc).__name__, "tries": tries, "seconds": clock() - start, "reasons": reasons}
        status = response.status_code
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        error = body.get("error") or {}
        details = error.get("details") or {}
        if status == 429:
            reasons.append(str(details.get("reason") or error.get("code")))
            wait = float(response.headers.get("Retry-After", "5"))
            if clock() - start + wait > max_wait:  # the next try would start after the budget
                return {"file": path.name, "kind": ext, "status": 429, "tries": tries, "seconds": clock() - start, "reasons": reasons}
            sleep(wait)
            if clock() - start > max_wait:  # the sleep ended after the budget: no retry starts outside it
                return {"file": path.name, "kind": ext, "status": 429, "tries": tries, "seconds": clock() - start, "reasons": reasons}
            continue
        return {
            "file": path.name, "kind": ext, "status": status, "code": error.get("code"), "tries": tries,
            "seconds": clock() - start, "reasons": reasons, "user_reason": bool(details.get("user_reason")),
        }


def judge(results: list[dict], profile: str, oom_before: int, oom_after: int, restarts_before: int | None = 0,
          restarts_after: int | None = 0, start_id_before: str | None = None, start_id_after: str | None = None) -> dict:
    problems: list[str] = []
    checked = ["oom_kill delta"]
    if not results:
        problems.append("no results: nothing was posted (a wrong --corpus path?)")
    killed = oom_after - oom_before
    restarted = (restarts_after or 0) - (restarts_before or 0)
    start_changed = start_id_before is not None and start_id_after is not None and start_id_before != start_id_after
    if profile == "control" and results:
        return {"verdict": "pass", "kill_reproduced": killed > 0 or restarted > 0 or start_changed,
                "oom_kill_delta": killed, "restart_delta": restarted, "problems": [], "files": len(results)}
    if restarts_before is None or restarts_after is None:
        problems.append("restart counts were not given: a restarted container resets oom_kill to 0")
    else:
        checked.append("restart count")
    if start_id_before is not None:
        if start_id_after is None:
            problems.append("Docling's start_id was given before and could not be read after: Docling is down or unreachable")
        else:
            checked.append("Docling start_id")
    if killed != 0:
        problems.append(f"oom_kill rose by {killed}")
    if restarted != 0:
        problems.append(f"the container restarted {restarted} time(s): its oom_kill count started again at 0")
    if start_changed:
        problems.append("Docling's start_id changed: the monitor restarted it")
    for r in results:
        if r.get("status") is None:
            problems.append(f"{r['file']}: connection error {r.get('error')}")
        elif r["status"] not in ALLOWED:
            problems.append(f"{r['file']}: status {r['status']}")
        elif r["status"] == 422 and r.get("code") != MEMORY_TOO_SMALL:
            problems.append(f"{r['file']}: 422 {r.get('code')}, not the guard's {MEMORY_TOO_SMALL}")  # a parser failure is also a 422
        elif r["status"] == 429 and (r.get("reasons") or [None])[-1] != "pod_memory":
            problems.append(f"{r['file']}: 429 for {(r.get('reasons') or [None])[-1]}, not pod_memory")
    if profile in ("every-file-200", "at-minimum", "concurrent"):
        problems += [f"{r['file']}: not 200 (status {r.get('status')})" for r in results if r.get("status") != 200]
    if profile == "at-minimum":
        problems += [f"{r['file']}: terminal 422 at or above the documented minimum" for r in results if r.get("status") == 422]
    if profile == "tiny-1536":
        for r in results:
            want = 422 if r.get("kind") in TERMINAL_KINDS else 200
            if r.get("status") != want:
                problems.append(f"{r['file']}: expected {want}, got {r.get('status')}")
            elif want == 422 and not r.get("user_reason"):
                problems.append(f"{r['file']}: a 422 without details.user_reason")
    return {"verdict": "pass" if not problems else "fail", "problems": problems, "files": len(results), "checks_run": checked,
            "answers": {str(s): sum(1 for r in results if r.get("status") == s) for s in {r.get("status") for r in results}},
            "longest_wait_seconds": max((r.get("seconds", 0) for r in results), default=0)}


def _run(args: argparse.Namespace) -> int:
    files = sorted(p for p in Path(args.corpus).iterdir() if p.is_file()) * args.rounds
    if not files:
        print(json.dumps({"error": f"no files in {args.corpus}"}))
        return 1
    token = os.environ.get(args.token_env) if args.token_env else None
    with httpx.Client(timeout=httpx.Timeout(args.max_wait + 60)) as client:
        def one(path: Path) -> dict:
            result = post_one(client, args.url.rstrip("/"), path, token, args.max_wait)
            result["pod_memory"] = _pod_memory(client, args.health_url)
            return result

        with ThreadPoolExecutor(args.concurrency) as pool:
            results = list(pool.map(one, files))
        docling = None
        if args.docling_url:
            try:
                docling = client.get(f"{args.docling_url.rstrip('/')}/health", timeout=10).json().get("start_id")
            except (httpx.HTTPError, ValueError):
                docling = None
    with open(args.out, "w", encoding="utf-8") as out:
        for r in results:
            out.write(json.dumps(r) + "\n")
        out.write(json.dumps({"docling_start_id": docling}) + "\n")
    print(json.dumps({"files": len(results), "answers": {str(s): sum(1 for r in results if r.get("status") == s) for s in {r.get("status") for r in results}}}))
    return 0


def _judge(args: argparse.Namespace) -> int:
    rows = [json.loads(line) for line in Path(args.results).read_text(encoding="utf-8").splitlines() if line.strip()]
    results = [r for r in rows if "file" in r]
    start_after = next((r.get("docling_start_id") for r in rows if "docling_start_id" in r), None)
    verdict = judge(results, args.profile, args.oom_before, args.oom_after, args.restarts_before, args.restarts_after,
                    args.start_id_before, args.start_id_after or start_after)
    settled = [r["pod_memory"]["settled_bytes"] for r in results if r.get("pod_memory") and r["pod_memory"].get("settled_bytes")]
    verdict["highest_settled_bytes"] = max(settled, default=None)
    verdict["settled_recorded"] = bool(settled)
    verdict["persistently_full"] = any((r.get("pod_memory") or {}).get("persistently_full") for r in results)
    print(json.dumps(verdict), flush=True)
    return 0 if verdict["verdict"] == "pass" else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--url", required=True)
    run.add_argument("--corpus", required=True)
    run.add_argument("--out", required=True)
    run.add_argument("--token-env", default="")
    run.add_argument("--concurrency", type=int, default=1)
    run.add_argument("--max-wait", type=float, default=900.0)
    run.add_argument("--rounds", type=int, default=1)
    run.add_argument("--health-url")
    run.add_argument("--docling-url")
    j = sub.add_parser("judge")
    j.add_argument("--results", required=True)
    j.add_argument("--profile", choices=PROFILES, required=True)
    j.add_argument("--oom-before", type=int, required=True)
    j.add_argument("--oom-after", type=int, required=True)
    j.add_argument("--restarts-before", type=int)
    j.add_argument("--restarts-after", type=int)
    j.add_argument("--start-id-before")
    j.add_argument("--start-id-after")
    args = ap.parse_args(argv)
    return _run(args) if args.cmd == "run" else _judge(args)


if __name__ == "__main__":
    sys.exit(main())
