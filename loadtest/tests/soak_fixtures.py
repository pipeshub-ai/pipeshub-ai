"""Builds the files `soak_report` reads, so verdict rules can be tested on exact inputs."""

from __future__ import annotations

import json
from pathlib import Path

MB = 1024 * 1024
START = 1_800_000_000.0
INTERVAL = 5.0


def sample(
    container: str,
    service: str,
    pid: int,
    start: int,
    k: int,
    *,
    rss_mb: float,
    cpu_s: float,
    main: bool = True,
    ppid: int = 1,
    cch_s: float = 0.0,
    fds: int = 5,
) -> dict:
    return {
        "type": "sample",
        "container": container,
        "service": service,
        "pid": pid,
        "start": start,
        "main": main,
        "ppid": ppid,
        "t": START + k * INTERVAL,
        "mono_ns": int(k * INTERVAL * 1e9) + 10**12,
        "cpu_s": cpu_s,
        "cch_s": cch_s,
        "rss_anon": int(rss_mb * MB),
        "rss_bytes": int(rss_mb * MB),
        "threads": 4,
        "fds": fds,
        "cpu_percent": None,
    }


def cgroup(
    container: str,
    k: int,
    *,
    anon_mb: float,
    max_mb: float = 512.0,
    file_mb: float = 0.0,
    kernel_mb: float = 0.0,
    slab_reclaimable_mb: float = 0.0,
    oom_kill: int = 0,
    cg_id: int = 1,
) -> dict:
    return {
        "type": "cgroup",
        "container": container,
        "t": START + k * INTERVAL,
        "mono_ns": int(k * INTERVAL * 1e9) + 10**12,
        "cg_id": cg_id,
        "anon": int(anon_mb * MB),
        "shmem": 0,
        "file": int(file_mb * MB),
        "kernel": int(kernel_mb * MB),
        "slab_reclaimable": int(slab_reclaimable_mb * MB),
        "mem_max": int(max_mb * MB),
        "mem_current": int((anon_mb + file_mb + kernel_mb) * MB),
        "mem_peak": int((anon_mb + file_mb + kernel_mb) * MB),
        "oom_kill": oom_kill,
        "usage_usec": 0,
    }


def write_run(
    out: Path,
    rows: list,
    *,
    marks: list | None = None,
    ticks: int,
    table: dict | None = None,
    truncated: bool = False,
    classified: tuple = ("indexing",),
    classified_containers: tuple | None = None,
) -> Path:
    if classified_containers is None:  # run_soak classifies the containers its sampler ran in
        classified_containers = tuple(sorted({r["container"] for r in rows if r.get("type") == "sample"}))
    out.mkdir(parents=True, exist_ok=True)
    (out / "meta.json").write_text(
        json.dumps({"started_at": START, "plan": {"interval_s": INTERVAL, "classified_services": list(classified)}})
    )
    (out / "end.json").write_text(
        json.dumps(
            {
                "ended_at": START + ticks * INTERVAL,
                "interval_s": INTERVAL,
                "truncated": truncated,
                "classified": list(classified_containers),  # container names, as run_soak writes them
                "classified_services": list(classified),
            }
        )
    )
    with (out / "samples.jsonl").open("w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
        if truncated:
            fh.write(json.dumps({"type": "truncated", "t": START, "bytes": 1}) + "\n")
    with (out / "marks.jsonl").open("w") as fh:
        for m in marks or []:
            fh.write(json.dumps({"type": "mark", "expect": {}, "until_s": None, "warmup_s": None, **m}) + "\n")
    if table is not None:
        (out / "logs.json").write_text(json.dumps(table))
    return out


def quiet_run(
    out: Path,
    *,
    ticks: int = 1080,
    extra: list | None = None,
    marks: list | None = None,
    table: dict | None = None,
    truncated: bool = False,
    rss=lambda k: 400.0,
    cpu=lambda k: 0.01 * k * INTERVAL,
    anon=lambda k: 100.0,
) -> Path:
    """An hour and a half of a flat service and a flat container."""
    rows = []
    for k in range(ticks):
        rows.append(sample("app", "indexing", 10, 100, k, rss_mb=rss(k), cpu_s=cpu(k)))
        rows.append(cgroup("app", k, anon_mb=anon(k)))
    return write_run(out, rows + (extra or []), marks=marks, ticks=ticks, table=table, truncated=truncated)
