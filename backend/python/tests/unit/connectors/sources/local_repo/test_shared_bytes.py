"""What a repository holds is the bytes of its distinct objects: a file many paths share is held once, superseded versions count until collected, and the
counter equals a recount after every kind of change."""

# ruff: noqa: ANN201, ANN202, ANN001
from __future__ import annotations

import hashlib
import random

import pytest

from app.connectors.sources.local_repo import budget, store
from app.connectors.sources.local_repo.manifest_db import ManifestDB

KEY = "repo-key-0001"


def sha(t):
    return hashlib.sha256(t.encode()).hexdigest()


def e(p, t):
    return {"path": p, "sha256": sha(t), "content": t}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    store._e1_checked.clear()
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    return r


def held(repo):
    with repo._db().read() as conn:
        counter = int(ManifestDB.get_meta(conn, "physical_bytes", "0"))
        shas, recount = ManifestDB.refs_recount(conn)
        refs = conn.execute("SELECT COUNT(*), COALESCE(SUM(blocks), 0) FROM refs").fetchone()
    assert counter == recount == refs[1] and shas == refs[0], (counter, recount, refs)
    return counter


def test_identical_files_on_many_paths_are_held_once(repo):
    repo.store([e(f"d{i}/OWNERS", "someone@example.com\n") for i in range(40)])
    assert held(repo) == budget.physical(len("someone@example.com\n"))  # one block, not forty
    repo.commit()
    assert held(repo) == 4096
    repo.diff([], False, [f"d{i}/OWNERS" for i in range(39)])  # all but one removed: the bytes are still held by the last
    assert held(repo) == 4096 + 0
    repo.diff([], False, ["d39/OWNERS"])
    repo.commit()  # nothing names the bytes now; the history of the removed versions is collected at the commit
    assert held(repo) == 0


def test_a_superseded_version_counts_until_it_is_collected(repo):
    repo.store([e("a.py", "one\n")])
    repo.commit()
    lease, g = repo.pin_lease(3600)
    repo.store([e("a.py", "two\n")])
    repo.commit()
    assert held(repo) == 2 * 4096  # the version a reader of g still sees, and the current one
    repo.release_lease(lease)
    repo.commit()
    repo.janitor()
    assert held(repo) == 4096


def test_a_second_path_to_bytes_the_repository_already_holds_costs_no_space_even_when_the_volume_is_full(repo, monkeypatch):
    monkeypatch.setattr(budget, "statvfs", lambda path: (10 * 1024**3, 10 * 1024**3, 100 * 1024**3))
    repo.store([e("a.py", "same bytes\n")])
    monkeypatch.setattr(budget, "statvfs", lambda path: (1024, 10 * 1024**3, 100 * 1024**3))  # no room at all
    stored, rejected = repo.store([e("b.py", "same bytes\n"), e("c.py", "new bytes\n")])
    assert stored == ["b.py"] and rejected == [{"path": "c.py", "reason": "insufficient_space"}]


@pytest.mark.parametrize("seed", [3, 14, 159, "fresh"])
def test_the_counter_equals_a_recount_after_random_pushes_commits_removals_and_collection(repo, seed):
    seed = random.SystemRandom().randrange(2**31) if seed == "fresh" else seed
    print("seed", seed)
    rng = random.Random(seed)
    texts = [f"content {i}\n" * rng.randint(1, 600) for i in range(8)]  # few contents, so paths share them
    leases = []
    repo.store([e("d0/f0.py", texts[0])])
    for step in range(60):
        op = rng.choice(["push", "push", "remove", "commit", "lease", "release", "janitor", "folder"])
        if op == "push":
            repo.store([e(f"d{rng.randint(0, 4)}/f{rng.randint(0, 9)}.py", rng.choice(texts)) for _ in range(rng.randint(1, 4))])
        elif op == "remove":
            repo.diff([], False, [f"d{rng.randint(0, 4)}/f{rng.randint(0, 9)}.py"])
        elif op == "commit":
            repo.commit()
        elif op == "lease":
            leases.append(repo.pin_lease(3600)[0])
        elif op == "release" and leases:
            repo.release_lease(leases.pop())
        elif op == "janitor":
            repo.janitor()
        elif op == "folder":
            repo.store([e(f"d{rng.randint(0, 4)}", rng.choice(texts))])  # a file where a folder was, or the reverse: ancestors superseded
        held(repo)


def test_an_older_writers_figure_is_replaced_by_the_recount_after_a_rollback(repo, tmp_path):
    from tests.support.old_release_e1 import store as old

    repo.store([e("a.py", "a\n"), e("b.py", "a\n")])
    repo.commit()
    prior = old.Repo("org1", "user1", KEY, base=tmp_path)
    prior.store([{"path": "c.py", "sha256": sha("c\n"), "content": "c\n"}])  # its own per-row figure overwrites the counter
    prior.commit()
    store._e1_checked.clear()
    again = store.Repo("org1", "user1", KEY, base=tmp_path)
    again.manifest()
    assert held(again) == 2 * 4096


def test_a_database_made_before_the_counts_is_counted_on_first_open(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    r.store([e("a.py", "x\n"), e("b.py", "x\n"), e("c.py", "y\n")])
    with r._db().tx() as conn:  # as the earlier version left it: no refs, no built marker, a per-row figure
        conn.execute("DROP TRIGGER files_refs_ins")
        conn.execute("DROP TRIGGER files_refs_del")
        conn.execute("DROP TRIGGER files_refs_upd")
        conn.execute("DELETE FROM refs")
        conn.execute("DELETE FROM meta WHERE k = 'refs_built'")
        conn.execute("UPDATE meta SET v = '12288' WHERE k = 'physical_bytes'")
    assert held(store.Repo("org1", "user1", KEY, base=tmp_path)) == 2 * 4096
