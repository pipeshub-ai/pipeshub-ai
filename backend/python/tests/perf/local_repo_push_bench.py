"""Cost of a Local Repository push at size: upload batches, the diff, and the commit (request, build, progress).

usage: python tests/perf/local_repo_push_bench.py <syncfs|fdatasync> <files> [batch=100]
Run it on a scratch store (it makes one under $TMPDIR). The slice's gate cites its numbers: per-batch time flat in the manifest size, the diff cost per
unchanged entry, the commit request returning in milliseconds, and the build's wall and CPU time per file.
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.connectors.sources.local_repo import store  # noqa: E402


FOLDERS = int(os.environ.get("BENCH_FOLDERS") or 0)  # with it set, files spread over this many folders (a large monorepo: about 35,000 folders for 315,000 files)


def files(lo: int, hi: int) -> list[dict[str, str]]:
    return [{"path": (f"d{i % FOLDERS}/f{i}.py" if FOLDERS else f"d{i % 50}/s{i % 7}/f{i}.py"), "sha256": hashlib.sha256(f"{i}\n".encode()).hexdigest(), "content": f"{i}\n"} for i in range(lo, hi)]


def main() -> None:
    mode, total = sys.argv[1], int(sys.argv[2])
    batch = int(sys.argv[3]) if len(sys.argv) > 3 else 100
    base = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
    os.environ[store.BASE_ENV] = base
    os.environ["PIPESHUB_LOCAL_REPO_MAX_FILES"] = str(total * 10)
    os.environ["PIPESHUB_LOCAL_REPO_SYNCFS"] = "1" if mode == "syncfs" else "0"  # "fdatasync" (the default) is the per-object form
    repo = store.Repo("o", "u", "repo-key-0001")
    repo.save_meta(name="bench")
    times = []
    for b in range(0, total, batch):
        t = time.perf_counter()
        repo.store(files(b, b + batch))
        times.append(time.perf_counter() - t)
    mean, ordered = sum(times) / len(times), sorted(times)
    p99 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]
    print(f"{mode}: {total} files, batches of {batch}: mean {mean:.2f}s median {ordered[len(ordered) // 2]:.2f}s p99 {p99:.2f}s max {ordered[-1]:.2f}s; "
          f"315k projection {mean * 315000 / batch / 3600:.1f} h (at p99: {p99 * 315000 / batch / 3600:.1f} h)", flush=True)
    t = time.perf_counter()
    status = repo.request_commit()
    request_s = time.perf_counter() - t
    cpu0, wall0, last = time.process_time(), time.perf_counter(), None
    while True:
        status = repo.commit_status()
        if status["committedEpoch"] >= status["epoch"] or status["state"] == "failed":
            break
        if status["progress"]["done"] != last:
            last = status["progress"]["done"]
        time.sleep(1)
    wall = time.perf_counter() - wall0 + request_s
    cpu = time.process_time() - cpu0
    print(f"commit: request returned in {request_s * 1000:.0f} ms; build {status['state']} wall {wall:.0f}s ({wall / total * 1e6:.0f} us/file), process cpu {cpu:.0f}s ({cpu / total * 1e6:.0f} us/file); 315k projection {wall / total * 315000:.0f}s", flush=True)
    repo.store([{"path": files(0, 1)[0]["path"], "sha256": hashlib.sha256(b"changed\n").hexdigest(), "content": "changed\n"}])  # a re-push of one changed file
    t = time.perf_counter()
    again = repo.request_commit()
    repo.wait_commit(again["epoch"])
    print(f"re-push of one file: commit wall {time.perf_counter() - t:.1f}s ({(time.perf_counter() - t) / total * 1e6:.0f} us per file of the repository)", flush=True)
    page = files(1, min(total, 2000))
    entries = [{"path": f["path"], "sha256": f["sha256"], "size": len(f["content"])} for f in page]
    t = time.perf_counter()
    out = repo.diff(entries, False, [])
    dt = time.perf_counter() - t
    print(f"diff: {len(entries)} unchanged entries at a {total} manifest: {dt:.2f}s = {dt / len(entries) * 1000:.3f} ms/entry (unchanged {out.unchanged})", flush=True)


if __name__ == "__main__":
    main()
