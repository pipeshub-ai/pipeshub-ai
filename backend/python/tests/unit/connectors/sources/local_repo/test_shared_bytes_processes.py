"""Several real processes writing one repository that shares bytes between paths, while the collection of what no row names runs: the counts stay exact and no
row names an object that is gone."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib
import multiprocessing as mp
import os
import pathlib
import random
import time

import pytest

from app.connectors.sources.local_repo import store
from app.connectors.sources.local_repo.manifest_db import ManifestDB

KEY = "repo-key-0001"
SEED = int(os.environ.get("QA_E4_SEED") or random.SystemRandom().randrange(2**31))


def sha(t):
    return hashlib.sha256(t.encode()).hexdigest()


def e(p, t):
    return {"path": p, "sha256": sha(t), "content": t}


def refs_exact(repo):
    """refs equal, sha by sha, the rows naming it (``n_all``: rows that hold bytes; ``n_ch``: those with an inode of their own in a generation, the
    committed ones and the history), and the counter equals what that costs: one inode for the object, one for each path that has its own."""
    with repo._db(create=True).read() as conn:
        rows = {s: (n, c, b) for s, n, c, b in conn.execute(
            "SELECT sha, COUNT(*), SUM(ch), MAX(MAX(blocks, ((size + 4095) / 4096) * 4096)) FROM "
            "(SELECT sha, size, blocks, CASE state WHEN 0 THEN 1 ELSE 0 END AS ch FROM files WHERE state != 2 "
            "UNION ALL SELECT sha, size, blocks, 1 FROM history) GROUP BY sha")}
        refs = {s: (n, c, b) for s, n, c, b in conn.execute("SELECT sha, n_all, n_ch, blocks FROM refs")}
        counter = int(ManifestDB.get_meta(conn, "physical_bytes", "0"))
    assert refs == rows
    assert counter == sum(b * max(1, c) for _, c, b in rows.values())


def _writer(base, seed, n):
    os.environ[store.BASE_ENV] = base
    r = store.Repo("org1", "user1", KEY, base=pathlib.Path(base))
    rng = random.Random(seed)
    shared = ["shared content\n" * 500, "other shared\n" * 300]

    def retry(f, *a):
        for _ in range(400):
            try:
                return f(*a)
            except store.StoreError as exc:
                if exc.reason != "repository_busy":
                    raise
                time.sleep(0.02)
        raise RuntimeError("busy for 8 s")

    for i in range(n):
        op = rng.random()
        if op < 0.6:
            stored, rejected = retry(r.store, [e(f"w{seed}/p{rng.randint(0, 5)}.py", rng.choice([*shared, f"own {seed} {i}\n"]))])
            assert rejected == [], rejected  # an upload that was refused would leave nothing for the checks after the run to find wrong
        elif op < 0.75:
            retry(r.diff, [], False, [f"w{seed}/p{rng.randint(0, 5)}.py"])
        elif op < 0.85:
            retry(r.commit)
        else:
            retry(r.janitor)


@pytest.mark.timeout(900)
def test_three_processes_sharing_bytes_with_collection_racing(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    print("seed", SEED)
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    assert r.store([e("seed.py", "shared content\n" * 500)])[1] == []
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=_writer, args=(str(tmp_path), SEED + k, 40)) for k in range(3)]
    try:
        for p in procs:
            p.start()
        for p in procs:
            p.join(240)
            assert p.exitcode == 0, p.exitcode
    finally:
        for p in procs:  # a join that timed out or an assertion that failed must not leave a writer running into the next test
            if p.is_alive():
                p.terminate()
                p.join(10)
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.commit()
    r.janitor()
    refs_exact(r)
    with r._db().read() as conn:
        named = {s for (s,) in conn.execute("SELECT sha FROM files WHERE state != 2 UNION SELECT sha FROM history")}
    assert [s for s in named if not r._object(s).is_file()] == []
