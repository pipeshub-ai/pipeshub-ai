"""In-container resource sampler.

Piped (after `processes.py`, see `processes.payload()`) into
`docker exec -i <container> python3 -` and emits one JSON object per line on
stdout. Deliberately stdlib-only and /proc-based: the app image's interpreter is
not guaranteed to have psutil on the path the services run under, and a sampler
that fails to start silently costs a whole test run.

Not runnable on its own: piping this file alone fails on its import of `processes`. Build the script with
`python3 loadtest/lt/processes.py` (prints `payload()`) and pipe that, for `kubectl exec -i` as for `docker exec -i`.

Usage (argv): interval_seconds  duration_seconds  [stop_file]  [options_json]

The agent only reads and emits. It writes **cumulative** counters plus a
monotonic timestamp (`mono_ns`); every delta, rate and decision is computed
host-side, so a segment boundary loses no interval. `cpu_percent` is kept on
each row for the `lt run` readers; it uses the monotonic clock.

`duration` is the agent's own deadline. `docker exec` does not kill the process
it started when the client goes away, so the deadline (one segment in a soak)
and the stop file bound what a killed host leaves behind.

options_json keys: `cgroup` (read the container's cgroup v2 files each tick),
`vm` (also read /proc/stat, meminfo and pressure), `pss_s` (PSS cadence, 0 =
off), `pss_only` (emit only PSS rows, for a run under the service's uid).
"""

from __future__ import annotations

import json
import os
import sys
import time

from .processes import classify, label_tree  # noqa: F401  # host-only

# Guarded so the module imports on non-Linux for its parsing tests; the values
# only ever matter inside the container, where sysconf is present.
TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096

CGROUP_ROOT = "/sys/fs/cgroup"
CGROUP_FILES = (
    "cpu.stat",
    "memory.current",
    "memory.stat",
    "memory.events",
    "memory.peak",
    "memory.max",
    "memory.pressure",
)


def read_cmdline(pid):
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        return ""


def read_ppid(pid):
    try:
        with open("/proc/%s/status" % pid) as fh:
            for line in fh:
                if line.startswith("PPid:"):
                    return int(line.split()[1])
    except (OSError, IndexError, ValueError):
        return None
    return None


def parse_stat_ext(raw):
    """All of /proc/<pid>/stat the sampler uses.

    comm (field 2) is parenthesised and may itself contain spaces and
    parentheses, so the split must start after the *last* ')'. After that,
    index 0 is field 3: ppid (4) at 1, utime (14) at 11, stime (15) at 12,
    cutime (16) at 13, cstime (17) at 14, num_threads (20) at 17, starttime
    (22) at 19 and rss-in-pages (24) at 21.
    """
    f = raw[raw.rfind(")") + 2 :].split()
    return {
        "ppid": int(f[1]),
        "ticks": int(f[11]) + int(f[12]),
        "child_ticks": int(f[13]) + int(f[14]),
        "threads": int(f[17]),
        "start": int(f[19]),
        "rss": int(f[21]) * PAGE,
    }


def parse_stat(raw):
    """Parse /proc/<pid>/stat -> (cpu_ticks, rss_bytes, num_threads)."""
    s = parse_stat_ext(raw)
    return s["ticks"], s["rss"], s["threads"]


def read_stat(pid):
    """Return (cpu_ticks, rss_bytes, num_threads) or None if the pid is gone."""
    try:
        with open("/proc/%d/stat" % pid) as fh:
            return parse_stat(fh.read())
    except (OSError, IndexError, ValueError):
        return None


def parse_status(raw):
    """RssAnon, RssFile (bytes, None when the kernel lacks them) and the uid."""
    out = {"rss_anon": None, "rss_file": None, "uid": None, "gid": None}
    for line in raw.splitlines():
        if line.startswith("RssAnon:"):
            out["rss_anon"] = int(line.split()[1]) * 1024
        elif line.startswith("RssFile:"):
            out["rss_file"] = int(line.split()[1]) * 1024
        elif line.startswith("Uid:"):
            out["uid"] = int(line.split()[1])
        elif line.startswith("Gid:"):
            out["gid"] = int(line.split()[1])
    return out


def count_fds(pid):
    """(count, error). -1 plus `permission_denied` / `gone` instead of a bare -1."""
    try:
        return len(os.listdir("/proc/%d/fd" % pid)), None
    except PermissionError:
        return -1, "permission_denied"
    except OSError:
        return -1, "gone"


def read_pss(pid):
    """(bytes, error) from smaps_rollup."""
    try:
        with open("/proc/%d/smaps_rollup" % pid) as fh:
            for line in fh:
                if line.startswith("Pss:"):
                    return int(line.split()[1]) * 1024, None
    except PermissionError:
        return None, "permission_denied"
    except OSError:
        return None, "gone"
    return None, "unavailable"


def _kv(text):
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return out


def parse_cgroup(files, inode=None):
    """cgroup v2 file contents ({name: text}) -> one flat record.

    The one parser: the agent feeds it files it read, the host feeds it the
    output of a `cat` in a container that has no python.
    """
    stat = _kv(files.get("memory.stat", ""))
    events = _kv(files.get("memory.events", ""))
    cpu = _kv(files.get("cpu.stat", ""))

    def one(name):
        text = (files.get(name) or "").strip()
        if not text or text == "max":
            return None
        try:
            return int(text)
        except ValueError:
            return None

    psi = {}
    for line in (files.get("memory.pressure") or "").splitlines():
        parts = line.split()
        if parts and parts[0] in ("some", "full"):
            for item in parts[1:]:
                key, _, val = item.partition("=")
                if key == "avg10":
                    psi[parts[0]] = float(val)
    return {
        "cg_id": inode,
        "usage_usec": cpu.get("usage_usec"),
        "mem_current": one("memory.current"),
        "mem_peak": one("memory.peak"),
        "mem_max": one("memory.max"),
        "anon": stat.get("anon"),
        "file": stat.get("file"),
        "inactive_file": stat.get("inactive_file"),
        "shmem": stat.get("shmem"),
        "kernel": stat.get("kernel", stat.get("kernel_stack", 0) + stat.get("slab", 0)),
        "slab_reclaimable": stat.get("slab_reclaimable", 0),
        "oom": events.get("oom"),
        "oom_kill": events.get("oom_kill"),
        "psi_some_avg10": psi.get("some"),
    }


def read_cgroup_files():
    files = {}
    for name in CGROUP_FILES:
        try:
            with open(os.path.join(CGROUP_ROOT, name)) as fh:
                files[name] = fh.read()
        except OSError:
            files[name] = ""
    try:
        inode = os.stat(CGROUP_ROOT).st_ino
    except OSError:
        inode = None
    return files, inode


def read_vm():
    out = {}
    try:
        with open("/proc/stat") as fh:
            parts = fh.readline().split()
        out["cpu_jiffies"] = [int(x) for x in parts[1:9]]  # user nice system idle iowait irq softirq steal
    except (OSError, ValueError):
        pass
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    out["mem_available_kb"] = int(line.split()[1])
    except (OSError, ValueError):
        pass
    for kind in ("cpu", "memory", "io"):
        try:
            with open("/proc/pressure/" + kind) as fh:
                for line in fh:
                    parts = line.split()
                    if parts and parts[0] == "some":
                        for item in parts[1:]:
                            key, _, val = item.partition("=")
                            if key == "avg10":
                                out["psi_%s_some_avg10" % kind] = float(val)
        except (OSError, ValueError):
            pass
    return out


def scan():
    """pid -> {label, main, ppid, start, uid}. Reads every process once."""
    procs = {}
    try:
        entries = os.listdir("/proc")
    except OSError:  # not Linux: nothing to sample
        entries = []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        cmd = read_cmdline(entry)
        ppid = read_ppid(entry)
        if not cmd or ppid is None:
            continue
        procs[pid] = (ppid, cmd)
    labels = label_tree(procs)
    found = {}
    for pid, lab in labels.items():
        if not lab.label:
            continue
        info = {"label": lab.label, "main": lab.main, "ppid": procs[pid][0], "start": None, "uid": None, "gid": None}
        try:
            with open("/proc/%d/stat" % pid) as fh:
                info["start"] = parse_stat_ext(fh.read())["start"]
            with open("/proc/%d/status" % pid) as fh:
                st2 = parse_status(fh.read())
                info["uid"], info["gid"] = st2["uid"], st2["gid"]
        except (OSError, IndexError, ValueError):
            pass
        found[pid] = info
    return found


def discover():
    """Map pid -> service label for every process we care about."""
    return {pid: info["label"] for pid, info in scan().items()}


def _emit(row):
    print(json.dumps(row, separators=(",", ":")), flush=True)


def _discovery(found, details):
    return {
        "type": "discovery",
        "pids": {str(k): v["label"] for k, v in found.items()},
        "procs": {
            str(k): [
                v["label"],
                details.get(k, {}).get("start"),
                v["main"],
                details.get(k, {}).get("uid"),
                details.get(k, {}).get("gid"),
            ]
            for k, v in found.items()
        },
        "agent_uid": os.getuid() if hasattr(os, "getuid") else None,
    }


def main():
    interval = float(sys.argv[1]) if len(sys.argv) > 1 else 1.0
    duration = float(sys.argv[2]) if len(sys.argv) > 2 else 3600.0
    stop_file = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] != "-" else None
    options = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}
    want_cgroup = bool(options.get("cgroup"))
    want_vm = bool(options.get("vm"))
    pss_every = float(options.get("pss_s", 0))
    pss_only = bool(options.get("pss_only"))

    start_mono = time.monotonic()
    deadline = start_mono + duration
    prev = {}  # (pid, start) -> (ticks, mono)
    details = {}
    pids = scan()
    last_discovery = time.monotonic()
    last_pss = -1e9

    _emit({"type": "clock", "t": round(time.time(), 3), "mono_ns": time.monotonic_ns()})
    if not pss_only:
        details.update({pid: {"start": v["start"], "uid": v["uid"], "gid": v["gid"]} for pid, v in pids.items()})
        _emit(_discovery(pids, details))

    def tick(first):
        nonlocal pids, last_discovery, last_pss
        mono = time.monotonic()
        now = time.time()
        mono_ns = time.monotonic_ns()
        rediscovered = False
        if mono - last_discovery > 15:
            pids = scan()
            last_discovery = mono
            rediscovered = True
        do_pss = pss_every > 0 and mono - last_pss >= pss_every
        if do_pss:
            last_pss = mono
        for pid in list(pids):
            info = pids[pid]
            try:
                with open("/proc/%d/stat" % pid) as fh:
                    st = parse_stat_ext(fh.read())
                with open("/proc/%d/status" % pid) as fh:
                    status = parse_status(fh.read())
            except (OSError, IndexError, ValueError):
                pids.pop(pid, None)
                continue
            key = (pid, st["start"])
            details[pid] = {"start": st["start"], "uid": status["uid"], "gid": status["gid"]}
            if pss_only:
                if do_pss:
                    pss, err = read_pss(pid)
                    row = {"type": "pss", "t": round(now, 3), "pid": pid, "start": st["start"]}
                    row.update({"pss": pss} if err is None else {"pss_err": err})
                    _emit(row)
                continue
            cpu = None
            if key in prev:
                pticks, pmono = prev[key]
                dt = mono - pmono
                if dt > 0:
                    cpu = (st["ticks"] - pticks) / TICKS / dt * 100.0
            prev[key] = (st["ticks"], mono)
            fds, fds_err = count_fds(pid)
            row = {
                "type": "sample",
                "t": round(now, 3),
                "mono_ns": mono_ns,
                "pid": pid,
                "start": st["start"],
                "ppid": st["ppid"],
                "service": info["label"],
                "main": info["main"],
                "cpu_percent": None if cpu is None else round(cpu, 2),
                "cpu_s": st["ticks"] / TICKS,
                "cch_s": st["child_ticks"] / TICKS,
                "rss_bytes": st["rss"],
                "rss_anon": status["rss_anon"],
                "rss_file": status["rss_file"],
                "threads": st["threads"],
                "fds": fds,
            }
            if fds_err:
                row["fds_err"] = fds_err
            if do_pss:
                pss, err = read_pss(pid)
                if err is None:
                    row["pss"] = pss
                else:
                    row["pss_err"] = err
            _emit(row)
        for gone in [k for k in prev if k[0] not in pids]:
            prev.pop(gone, None)
        if rediscovered and not pss_only:
            _emit(_discovery(pids, details))
        if want_cgroup and not pss_only:
            files, inode = read_cgroup_files()
            rec = {"type": "cgroup", "t": round(now, 3), "mono_ns": mono_ns}
            rec.update(parse_cgroup(files, inode))
            _emit(rec)
        if want_vm and not pss_only:
            rec = {"type": "vm", "t": round(now, 3), "mono_ns": mono_ns}
            rec.update(read_vm())
            _emit(rec)

    if duration > 0:
        tick(True)
    while time.monotonic() < deadline:
        time.sleep(max(0.0, min(interval, deadline - time.monotonic())))
        if stop_file and os.path.exists(stop_file):
            return
        tick(False)


if __name__ == "__main__":
    main()
