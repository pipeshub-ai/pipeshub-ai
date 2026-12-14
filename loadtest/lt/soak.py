"""Measure a running Compose stack for hours: `run_soak` and `mark`.

This module only collects. Everything it writes is plain files in `out_dir`
(`samples.jsonl`, `logs.json`, `marks.jsonl`, `meta.json`, `end.json`) and every
decision about them is in `soak_report`, so a verdict can be rebuilt, or the
thresholds changed, after the run.

Failure handling is the point of the structure:
  * every blocking read (`docker logs -f`, the agent's stdout) lives in its own
    thread, and stopping closes the child by its recorded pid, so a stop never
    waits on a quiet container;
  * the agent runs in segments (see `segments.py`), so a killed host leaves at
    most one segment of orphan;
  * the container list is re-read every round, because services scale.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .logscan import ClassTable, LogScanner, parse_docker_line
from .segments import BoundedWriter, SegmentSupervisor
from .target import ContainerRef, Target


class SoakRefused(RuntimeError):
    """The plan would write more than `max_output_mb` and `--coarsen` was not given."""


class RealClock:
    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()


@dataclass
class SoakPlan:
    duration_s: float
    interval_s: float = 5.0
    segment_s: float = 600.0
    #: `docker ps --filter` value that selects the stack, e.g. `label=com.docker.compose.project=soak`.
    label_filter: Optional[str] = None
    #: Containers (by name) whose logs are classified. Others are counted as unparsed.
    classified: tuple = ()
    round_s: float = 10.0
    state_s: float = 30.0
    pss_s: float = 60.0
    max_output_mb: float = 500.0
    coarsen: bool = False
    app_processes: int = 80
    sample_row_bytes: int = 330
    container_row_bytes: int = 420
    log_budget_mb: float = 5.0
    stop_grace_s: float = 5.0
    attach_window_s: float = 1.0
    snapshot_s: float = 60.0

    def to_dict(self) -> dict:
        return asdict(self)


def estimate_bytes(plan: SoakPlan, app_containers: int, other_containers: int) -> int:
    """Bytes the run would write: rows per interval times the run, plus the log budget."""
    ticks = plan.duration_s / plan.interval_s
    per_tick = (
        app_containers * (plan.app_processes * plan.sample_row_bytes + plan.container_row_bytes)
        + other_containers * plan.container_row_bytes
    )
    return int(ticks * per_tick + plan.log_budget_mb * 1024 * 1024)


def fit_plan(plan: SoakPlan, app_containers: int, other_containers: int) -> SoakPlan:
    """Refuse an oversize plan, or with `coarsen` raise this run's interval until it fits.
    Samples are never rotated or dropped to make room."""
    limit = plan.max_output_mb * 1024 * 1024
    need = estimate_bytes(plan, app_containers, other_containers)
    if need <= limit:
        return plan
    if not plan.coarsen:
        raise SoakRefused(
            f"expected {need / 1048576:.0f} MB of samples, over max_output_mb {plan.max_output_mb:.0f}. "
            "Raise the interval, shorten the run, or pass --coarsen to raise the interval for this run only."
        )
    budget = limit - plan.log_budget_mb * 1024 * 1024
    per_tick = (
        app_containers * (plan.app_processes * plan.sample_row_bytes + plan.container_row_bytes)
        + other_containers * plan.container_row_bytes
    )
    interval = plan.duration_s * per_tick / max(budget, 1)
    plan.interval_s = float(int(interval) + 1)
    return plan


def mark(
    out_dir: Path,
    kind: str,
    label: str,
    *,
    expect: Optional[dict] = None,
    until_s: Optional[float] = None,
    warmup_s: Optional[float] = None,
    clock: Optional[RealClock] = None,
) -> dict:
    """Append a phase record to `marks.jsonl`. `kind` is one of idle, load, fault.

    `expect` is `{"restart": {service: n}, "oom": {container: n}}`, valid until
    the next mark or `until_s` seconds. The file is append-only and its own, so a
    second process can write it while the run reads nothing of it.
    """
    if kind not in ("idle", "load", "fault"):
        raise ValueError("phase kind must be idle, load or fault")
    clock = clock or RealClock()
    row = {
        "type": "mark",
        "t": clock.now(),
        "kind": kind,
        "label": label,
        "expect": expect or {},
        "until_s": until_s,
        "warmup_s": warmup_s,
    }
    path = Path(out_dir) / "marks.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    return row


def parse_expect(items: list) -> dict:
    """`restart:svc:2`, `oom:container:1` -> {"restart": {"svc": 2}, "oom": {...}}."""
    out: dict = {"restart": {}, "oom": {}}
    for item in items or []:
        parts = item.split(":")
        if len(parts) != 3 or parts[0] not in out or not parts[2].isdigit() or not parts[1]:
            raise ValueError(f"--expect wants restart:<service>:<n> or oom:<container>:<n>, got {item!r}")
        out[parts[0]][parts[1]] = out[parts[0]].get(parts[1], 0) + int(parts[2])
    return out


class LogFollower:
    """`docker logs -f` for one container, reattaching after the stream ends.

    Docker's nanosecond timestamps stay integers. `--since` is inclusive, so after a reattach the lines stamped
    exactly at the boundary come back once more; those, and only those (the same nanosecond and the same text,
    as many times as they were seen), are dropped. A line with no docker timestamp is the docker client's own
    message (for example a closed socket), not container output, and is kept out of the counts.
    """

    CLIENT_LINES_KEPT = 5

    def __init__(
        self,
        target: Target,
        container: str,
        scanner: LogScanner,
        stop: threading.Event,
        since: float,
        clock,
        sink: Callable[[dict], None],
    ) -> None:
        self.target, self.container, self.scanner = target, container, scanner
        self.stop, self.since, self.clock, self.sink = stop, since, clock, sink
        start_ns = int(since * 1_000_000_000)
        self.tail: dict = {w: [start_ns, Counter()] for w in ("stdout", "stderr")}
        self.skip: dict = {}
        self.client_lines = 0
        self.stream = None
        self.pids: list = []
        self.thread = threading.Thread(target=self._run, name=f"logs-{container}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        stream = self.stream
        if stream is not None:
            stream.close()

    def feed(self, which: str, raw: str) -> None:
        parsed = parse_docker_line(raw)
        if parsed is None:
            self.client_lines += 1
            if self.client_lines <= self.CLIENT_LINES_KEPT:
                self.sink({"type": "log_client", "container": self.container, "t": self.clock.now(), "line": raw[:300]})
            return
        ns, text = parsed
        skip = self.skip.get(which)
        if skip is not None:
            if ns < skip[0]:
                return
            if ns == skip[0] and skip[1].get(text, 0) > 0:
                skip[1][text] -= 1
                return
            self.skip.pop(which, None)
        tail = self.tail[which]
        if ns != tail[0]:
            tail[0], tail[1] = ns, Counter()
        tail[1][text] += 1
        self.scanner.feed(which, ns / 1e9, text)

    def _since_arg(self) -> str:
        ns = max(t[0] for t in self.tail.values())
        self.skip = {w: [t[0], Counter(t[1])] for w, t in self.tail.items() if t[0] == ns and t[1]}
        return f"{ns // 1_000_000_000}.{ns % 1_000_000_000:09d}"

    def _read(self, stream, which: str) -> None:
        for raw in stream.lines(which):
            self.feed(which, raw)

    def _run(self) -> None:
        while not self.stop.is_set():
            try:
                stream = self.target.log_stream(self.container, self._since_arg())
            except Exception as exc:
                self.sink(
                    {
                        "type": "gap",
                        "container": self.container,
                        "t": self.clock.now(),
                        "reason": f"logs_start_failed: {exc}"[:200],
                    }
                )
                if self.stop.wait(2.0):
                    return
                continue
            self.stream = stream
            self.pids.append(stream.pid)
            readers = [threading.Thread(target=self._read, args=(stream, w), daemon=True) for w in ("stdout", "stderr")]
            for r in readers:
                r.start()
            for r in readers:
                while r.is_alive() and not self.stop.is_set():
                    r.join(0.5)
            stream.close()
            if self.stop.wait(2.0):
                return
            self.sink({"type": "gap", "container": self.container, "t": self.clock.now(), "reason": "logs_reattach"})


class CgroupPoller(threading.Thread):
    """cgroup counters by `cat`, for containers with no python3 (the datastores)."""

    def __init__(
        self,
        target: Target,
        container: str,
        sink: Callable[[dict], None],
        stop: threading.Event,
        interval_s: float,
        clock,
    ) -> None:
        super().__init__(name=f"cg-{container}", daemon=True)
        self.target, self.container, self.sink, self.stop, self.interval_s, self.clock = (
            target,
            container,
            sink,
            stop,
            interval_s,
            clock,
        )

    def run(self) -> None:
        while not self.stop.is_set():
            began = self.clock.monotonic()
            try:
                rec = self.target.read_cgroup(self.container)
                rec.update(
                    {
                        "type": "cgroup",
                        "container": self.container,
                        "t": round(self.clock.now(), 3),
                        "mono_ns": self.clock.monotonic_ns(),
                    }
                )
                self.sink(rec)
            except Exception as exc:
                self.sink(
                    {
                        "type": "gap",
                        "container": self.container,
                        "t": self.clock.now(),
                        "reason": f"cgroup_read_failed: {exc}"[:200],
                    }
                )
            self.stop.wait(max(0.0, self.interval_s - (self.clock.monotonic() - began)))


@dataclass
class _Workers:
    ref: ContainerRef
    threads: list = field(default_factory=list)
    supervisors: list = field(default_factory=list)
    follower: Optional[LogFollower] = None
    stop: threading.Event = field(default_factory=threading.Event)
    pss_users: set = field(default_factory=set)


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def run_soak(
    target: Target, clock, out_dir: Path, plan: SoakPlan, stop: threading.Event, stop_file: Optional[Path] = None
) -> dict:
    """Collect for `plan.duration_s`, or until `stop` is set or `stop_file` appears.

    Returns what ran: containers seen, segments, truncated, pids of every child
    started. The files in `out_dir` are the result.
    """
    out_dir = Path(out_dir)
    # Refuse before anything is written: a second run into the same directory would append to the first run's samples
    # and replace its meta.json.
    if (out_dir / "samples.jsonl").exists() or (out_dir / "meta.json").exists():
        raise SoakRefused(f"{out_dir} already holds a run; use a new --out directory (a second run would append to it)")
    out_dir.mkdir(parents=True, exist_ok=True)
    refs = target.containers(plan.label_filter)
    auto = not plan.classified  # no list given: a container with python3 is an app-image container
    classified = set(plan.classified)
    python_ok: dict = {}

    def is_app(ref: ContainerRef, attempts: int = 3) -> bool:
        if ref.name not in python_ok:
            # A container still starting or a busy daemon can fail a probe: ask up to `attempts` times. Only an answer
            # is remembered; "could not ask" is asked again next round (and the container is not measured until it is).
            for attempt in range(attempts):
                answer = target.has_python(ref.name)
                if answer is not None:
                    python_ok[ref.name] = answer
                    break
                if stop.wait(1.0 if attempt < attempts - 1 else 0):
                    break
        return ref.name in classified or (auto and python_ok.get(ref.name, False))

    app = [r for r in refs if is_app(r)]
    classified |= {r.name for r in app}
    classified_services = {r.service for r in app}
    plan = fit_plan(plan, len(app), len(refs) - len(app))
    started_wall = clock.now()
    (out_dir / "meta.json").write_text(
        json.dumps(
            {
                "started_at": started_wall,
                "plan": {**plan.to_dict(), "classified": sorted(classified)},
                "containers": [r.__dict__ for r in refs],
            }
        ),
        encoding="utf-8",
    )
    writer = BoundedWriter(out_dir / "samples.jsonl", int(plan.max_output_mb * 1024 * 1024))
    table = ClassTable()
    scanners: dict = {}
    token = f"{os.getpid()}-{int(started_wall)}"
    stop_path = f"/tmp/lt-soak-stop-{token}"
    workers: dict = {}
    children_pids: list = []
    lock = threading.Lock()

    def sink(row: dict) -> None:
        writer.write(row)

    def ensure(ref: ContainerRef, first_vm: bool) -> None:
        if auto and ref.name not in classified and ref.name not in python_ok:
            # Once per round, not three times: each ask can wait out the exec timeout, and this thread also takes the
            # state snapshots, so a wedged exec must not stall them for a minute every round.
            is_app(ref, attempts=1)
            if ref.name not in python_ok:
                sink({"type": "gap", "container": ref.name, "t": clock.now(), "reason": "python_probe_unanswered"})
                return  # not measured yet: the next round asks again
        w = _Workers(ref)
        workers[ref.id] = w
        sink(
            {
                "type": "membership",
                "t": clock.now(),
                "event": "added",
                "container": ref.name,
                "service": ref.service,
                "id": ref.id,
            }
        )
        is_classified = is_app(ref)
        if is_classified:
            classified.add(ref.name)
            classified_services.add(ref.service)
        scanner = scanners.get(ref.name) or LogScanner(
            ref.service, table, classified=is_classified, attach_window_s=plan.attach_window_s
        )
        scanners[ref.name] = scanner
        w.follower = LogFollower(target, ref.name, scanner, w.stop, started_wall, clock, sink)
        w.follower.start()
        if is_classified and python_ok.get(ref.name, True):

            def on_row(row: dict, _w=w) -> None:
                sink(row)
                if row.get("type") == "discovery":
                    with lock:
                        # uid:gid, because /proc access needs both to match the target's
                        ids = {
                            f"{v[3]}:{v[4] if len(v) > 4 and v[4] is not None else v[3]}"
                            for v in row.get("procs", {}).values()
                            if len(v) > 3 and v[3] is not None and v[3] != row.get("agent_uid")
                        }
                        fresh = ids - _w.pss_users
                        _w.pss_users |= fresh
                    for uid in sorted(fresh):
                        sup = SegmentSupervisor(
                            target,
                            _w.ref.name,
                            sink,
                            _w.stop,
                            interval_s=plan.interval_s,
                            segment_s=plan.segment_s,
                            stop_file=stop_path,
                            options={"pss_only": True, "pss_s": plan.pss_s},
                            user=uid,
                            now=clock.now,
                            name=f"pss-{_w.ref.name}-{uid}",
                        )
                        _w.supervisors.append(sup)
                        sup.start()

            sup = SegmentSupervisor(
                target,
                ref.name,
                on_row,
                w.stop,
                interval_s=plan.interval_s,
                segment_s=plan.segment_s,
                stop_file=stop_path,
                options={"cgroup": True, "vm": first_vm, "pss_s": plan.pss_s},
                now=clock.now,
            )
            w.supervisors.append(sup)
            sup.start()
        else:
            poller = CgroupPoller(target, ref.name, sink, w.stop, plan.interval_s, clock)
            w.threads.append(poller)
            poller.start()

    vm_name = app[0].name if app else None  # the vm series is read once, in the first classified container
    for ref in refs:
        ensure(ref, ref.name == vm_name)

    def snapshot() -> None:
        try:
            _write_json(out_dir / "logs.json", table.to_dict())
            writer.flush()
        except (OSError, RuntimeError) as exc:  # a failed snapshot must not end the run
            sink({"type": "gap", "container": "*", "t": clock.now(), "reason": f"snapshot_failed: {exc}"[:200]})

    deadline = clock.monotonic() + plan.duration_s
    next_round = clock.monotonic() + plan.round_s
    next_state = clock.monotonic()
    next_snapshot = clock.monotonic() + plan.snapshot_s
    reason = "duration"
    while True:
        now_m = clock.monotonic()
        if stop.is_set():
            reason = "stop"
            break
        if stop_file is not None and Path(stop_file).exists():
            reason = "stop_file"
            break
        if now_m >= deadline:
            break
        if now_m >= next_round:
            next_round = now_m + plan.round_s
            try:
                current = target.containers(plan.label_filter)
            except Exception as exc:
                sink({"type": "gap", "container": "*", "t": clock.now(), "reason": f"list_failed: {exc}"[:200]})
                current = None
            if current is not None:
                ids = {r.id for r in current}
                for ref in current:
                    if ref.id not in workers:
                        ensure(ref, False)
                for cid, w in list(workers.items()):
                    if cid not in ids:
                        try:  # a container that died (OOM-killed and left stopped) still has a last state to record
                            st = target.container_state(w.ref.name)
                            sink(
                                {
                                    "type": "state",
                                    "t": clock.now(),
                                    "container": w.ref.name,
                                    "id": st.id,
                                    "restart_count": st.restart_count,
                                    "oom_killed": st.oom_killed,
                                    "exit_code": st.exit_code,
                                    "running": st.running,
                                    "started_at": st.started_at,
                                }
                            )
                        except Exception:  # the container is gone for good
                            pass
                        sink(
                            {
                                "type": "membership",
                                "t": clock.now(),
                                "event": "removed",
                                "container": w.ref.name,
                                "id": cid,
                            }
                        )
                        w.stop.set()
                        if w.follower:
                            w.follower.close()
                        for s in w.supervisors:
                            s.close()
                        workers.pop(cid)
                        # a container that came back under the same name is a new id: ensure() ran above
        if now_m >= next_state:
            next_state = now_m + plan.state_s
            for w in list(workers.values()):
                try:
                    st = target.container_state(w.ref.name)
                    sink(
                        {
                            "type": "state",
                            "t": clock.now(),
                            "container": w.ref.name,
                            "id": st.id,
                            "restart_count": st.restart_count,
                            "oom_killed": st.oom_killed,
                            "exit_code": st.exit_code,
                            "running": st.running,
                            "started_at": st.started_at,
                        }
                    )
                except Exception as exc:
                    sink(
                        {
                            "type": "gap",
                            "container": w.ref.name,
                            "t": clock.now(),
                            "reason": f"state_failed: {exc}"[:200],
                        }
                    )
        if now_m >= next_snapshot:
            next_snapshot = now_m + plan.snapshot_s
            snapshot()
        stop.wait(min(1.0, max(0.05, plan.round_s / 10)))

    # -- stop: end every child, bounded, by recorded pid -----------------------
    stop.set()
    for w in workers.values():
        w.stop.set()
    for w in workers.values():
        # Ask the in-container agents to end now; the segment deadline is the backstop.
        try:
            target.run(["exec", w.ref.name, "touch", stop_path], timeout=10, check=False)
        except Exception:
            pass
    for w in workers.values():
        if w.follower:
            w.follower.close()
        for s in w.supervisors:
            s.close()
    join_deadline = time.monotonic() + plan.stop_grace_s
    for w in workers.values():
        parts = [w.follower.thread] if w.follower else []
        parts += w.supervisors + w.threads
        for t in parts:
            t.join(max(0.0, join_deadline - time.monotonic()))
    for w in workers.values():
        try:
            target.run(["exec", w.ref.name, "rm", "-f", stop_path], timeout=10, check=False)
        except Exception:
            pass
        if w.follower:
            children_pids += w.follower.pids
        for s in w.supervisors:
            children_pids += s.pids
    for sc in scanners.values():
        sc.flush()
    snapshot()
    summary = {
        "ended_at": clock.now(),
        "reason": reason,
        "containers": sorted({w.ref.name for w in workers.values()}),
        "segments": sum(s.segments for w in workers.values() for s in w.supervisors),
        "truncated": writer.truncated,
        "bytes": writer.bytes,
        "child_pids": children_pids,
        "interval_s": plan.interval_s,
        "classified": sorted(classified),
        "classified_services": sorted(classified_services),
    }
    writer.close()
    _write_json(out_dir / "end.json", summary)
    return summary
