"""The sync's listing at N files, snapshot mode vs tree mode (scan.walk), per file, with a .gitignore in a share of the folders.
Usage: python -I local_repo_snapshot_list_bench.py <backend/python> <tmpfs dir> N"""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from app.connectors.sources.local_folder import scan  # noqa: E402
from app.connectors.sources.local_repo import snapshot_walk, store  # noqa: E402

base, n = Path(sys.argv[2]), int(sys.argv[3])
os.environ[store.BASE_ENV] = str(base)
repo = store.Repo("org1", "user1", "repo-key-0001", base=base)
repo.save_meta(name="x")
batch = []
for i in range(n):
    batch.append({"path": f"d{i % 97}/e{(i // 97) % 61}/f{i}.cc", "sha256": hashlib.sha256(f"{i}\n".encode()).hexdigest(), "content": f"{i}\n"})
    if len(batch) == 2000:
        repo.store(batch)
        batch = []
gi = [{"path": f"d{j}/e{k}/.gitignore", "sha256": hashlib.sha256(b"*.tmp\n!keep.tmp\n").hexdigest(), "content": "*.tmp\n!keep.tmp\n"}
      for j in range(97) for k in range(0, 61, 4)]
repo.store(batch + gi)
repo.commit()
lease, g = repo.pin_lease(3600)


def read_gitignore(folder):
    row = repo.snapshot_row(g, f"{folder}/.gitignore" if folder else ".gitignore")
    if row is None:
        return None
    with os.fdopen(repo.open_object(row[0], row[1]), "rb") as f:
        return f.read().decode()


out = {"n": n}
t, c = time.perf_counter(), time.process_time()
snap = list(snapshot_walk.entries(repo.snapshot_entries(g), read_gitignore, [], 5 * 2**20, True, store.scan.PUSHED_REPO_IGNORES))
out.update(snapshot_entries=len(snap), snapshot_wall_s=round(time.perf_counter() - t, 2), snapshot_us_per_file=round((time.perf_counter() - t) * 1e6 / n, 1),
           snapshot_cpu_s=round(time.process_time() - c, 2))
t = time.perf_counter()
tree = list(scan.walk(repo.current_tree(), [], 5 * 2**20, True, scan.PUSHED_REPO_IGNORES, store.MAX_FILE_LINKS))
out.update(tree_entries=len(tree), tree_wall_s=round(time.perf_counter() - t, 2), tree_us_per_file=round((time.perf_counter() - t) * 1e6 / n, 1))
out["same_paths"] = sorted(e.rel for e in snap) == sorted(e.rel for e in tree)
print(json.dumps(out), flush=True)
