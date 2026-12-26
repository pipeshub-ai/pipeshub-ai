"""Generated worlds for the code id move: look-alike paths (a file or folder named like another's GitLab
encoding), stored by an older build under encoded ids or already raw, with raw twins, deleted files,
folder links an older compare wrote unencoded, store failures and any entry order. However the walk goes,
no live path loses its record, its key or its folder edge, and a walk that did not finish stamps nothing.

The fixed seeds run with the unit suite; ``GITLAB_CODE_WORLD_SEED`` and ``GITLAB_CODE_WORLD_COUNT`` pick
fresh ones.
"""

from __future__ import annotations

import os
import random
from urllib.parse import unquote

import gitlab_server_fake as fake
import pytest
from gitlab_world import WEB, blob, tree
from test_gitlab_code_id_behaviour import (
    KEY,
    add_raw_twin,
    as_old_build,
    enc,
    parents_drawn,
    stamp_of,
    synced_with,
    valid_stamp,
)
from test_gitlab_full_sync_unlink_behaviour import full_sync

FIRST = int(os.environ.get("GITLAB_CODE_WORLD_SEED", "7300"))
COUNT = int(os.environ.get("GITLAB_CODE_WORLD_COUNT", "60"))
POOL = [
    "a b/x.md", "a%20b/x.md", "a b/x/y.md", "a%20b/x/y.md", "a b/x/z.md",
    "é/x.md", "%C3%A9/x.md", "é.md", "%C3%A9.md",
    "q?/x.md", "q%3F/x.md", "my docs/sub dir/c.md", "my docs/a#b.md",
    "100%.md", "100%25.md", "plain/z.md", "日本/語.md", "%E6%97%A5%E6%9C%AC/語.md",
]


def folders(paths: set[str]) -> set[str]:
    return {"/".join(p.split("/")[:i]) for p in paths for i in range(1, p.count("/") + 1)}


def live_code(db) -> dict[str, str]:
    return {ext: r.id for ext, r in db.records.items() if ext.startswith("/acme/web/-/") and not r.is_deleted}


def keep_raw(db, ext: str) -> None:
    """A record the fixed build wrote after its deploy: raw id and raw parent, unless that id is taken."""
    old = db.records.get(enc(ext))
    if old is None or ext in db.records:
        return
    del db.records[enc(ext)]
    old.external_record_id = ext
    parent = ext.rpartition("/")[0]
    old.parent_external_record_id = parent if "/-/tree/HEAD/" in parent else None
    db.records[ext] = old


@pytest.mark.parametrize("seed", range(FIRST, FIRST + COUNT))
async def test_a_generated_world_keeps_every_record_and_key(harness, gitlab, db, checkpoints, monkeypatch,
                                                            seed) -> None:
    rng = random.Random(seed)
    chosen = set(rng.sample(POOL, rng.randint(3, len(POOL))))
    await synced_with(harness, gitlab, {p: f"# {p}\n" for p in chosen})
    before = live_code(db)
    upgrade = rng.random() < 0.8
    if upgrade:
        as_old_build(db, checkpoints)
        ids = sorted({blob(p) for p in chosen} | {tree(f) for f in folders(chosen)})
        for ext in ids:
            if rng.random() < 0.15:
                keep_raw(db, ext)
        for p in sorted(chosen):
            if rng.random() < 0.2 and enc(blob(p)) != blob(p) and blob(p) not in db.records:
                add_raw_twin(db, p)
    legacy = random.Random(seed + 1)
    if legacy.random() < 0.3:
        # A compare of an older build wrote the folders stored at their raw id, with an unencoded link
        # (and, in some builds, no tree sha). Not modelled: such a record with a sha for a folder whose name
        # holds an escape, which reads exactly as its look-alike's record from an older walk (the look-alike
        # may then take its key; see the explicit tests).
        for ext, r in db.records.items():
            if ext.startswith("/acme/web/-/tree/HEAD/") and tree(unquote(str(r.weburl).split("/-/tree/", 1)[-1].partition("/")[2])) == ext:
                r.weburl = "https://gitlab.example.com" + ext.replace("/-/tree/HEAD/", "/-/tree/main/", 1)
                keep_sha = legacy.random() < 0.5 and unquote(ext) == ext
                r.external_revision_id = r.external_revision_id if keep_sha else ""
    deleted = {p for p in sorted(chosen) if rng.random() < 0.2}
    if deleted:
        head = gitlab.change_files(WEB, delete=tuple(sorted(deleted)))
        checkpoints.points[KEY]["last_commit_sha"] = head
    live = chosen - deleted
    gitlab.graphql_page_size = rng.choice([1, 2, 3, 100])
    order = rng.choice(["sorted", "reversed", "shuffled"])
    real = fake._recursive_entries

    def ordered(*a) -> list:
        out = list(real(*a))
        if order == "reversed":
            out.reverse()
        elif order == "shuffled":
            random.Random(seed).shuffle(out)
        return out

    monkeypatch.setattr(fake, "_recursive_entries", ordered)
    real_move = db.on_records_moved
    fail_at = rng.choice([None, None, 0, 1, 2])
    calls: list[int] = []

    async def moved(moves) -> None:
        calls.append(1)
        if len(calls) - 1 == fail_at:
            raise RuntimeError("graph write timed out")
        await real_move(moves)

    monkeypatch.setattr(db, "on_records_moved", moved)
    ctx = f"seed={seed} upgrade={upgrade} order={order} page={gitlab.graphql_page_size} fail_at={fail_at} " \
          f"live={sorted(live)} deleted={sorted(deleted)}"
    pool = {blob(p) for p in chosen} | {tree(f) for f in folders(chosen)}
    want = (set(before) - pool) | {blob(p) for p in live} | {tree(f) for f in folders(live)}

    for attempt in range(3):
        if upgrade:
            await harness.sync()
        else:
            await full_sync(harness, checkpoints, db)
        now = live_code(db)
        if stamp_of(checkpoints) == valid_stamp(gitlab):
            break
        assert attempt == 0 and fail_at is not None and len(calls) > fail_at, f"{ctx}: a walk without a fault did not finish"
        for ext in want:
            assert ext in now or enc(ext) in now, f"{ctx}: an unfinished walk lost {ext}"
        checkpoints.points[KEY]["idSchemeTriedAt"] = 0  # the next attempt, a day later
    else:
        pytest.fail(f"{ctx}: three walks did not finish")

    assert set(now) == want, f"{ctx}\nextra={sorted(set(now) - want)}\nmissing={sorted(want - set(now))}"
    for ext in want & set(before):
        assert now[ext] == before[ext], f"{ctx}: {ext} changed key"
    for ext in want:
        path = ext.split("/-/", 1)[1].split("/", 2)[2]
        parent = tree(path.rpartition("/")[0]) if "/" in path else None
        assert db.records[ext].parent_external_record_id == parent, f"{ctx}: parent of {ext}"
    assert not parents_drawn(db), f"{ctx}: folder edges {parents_drawn(db)}"
