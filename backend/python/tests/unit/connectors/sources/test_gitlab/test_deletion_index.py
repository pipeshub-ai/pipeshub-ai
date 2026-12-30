"""The deleted-item check's stored index against a reference model: ``build`` drops every iid held by
more than one stored row, and ``add``/``mark`` keep it that way, with the right key, flag and live count."""

from __future__ import annotations

import os
import random

import pytest

from app.connectors.sources.gitlab import deletion_index as dix

from .deletion_world import T0

BASE = int(os.environ.get("GITLAB_DELETION_SEED_BASE", "7000"))


@pytest.mark.parametrize("seed", [BASE + i for i in range(40)])
def test_the_stored_index_matches_a_reference_model(seed: int) -> None:
    rnd = random.Random(seed)
    rows = [(rnd.randrange(1, 120), f"k{rnd.randrange(0, 10_000)}", rnd.randrange(0, 10**12), rnd.randrange(0, 10**12),
             rnd.choice([dix.LIVE, dix.LIVE, dix.TRASHED_BY_CONNECTOR, dix.TRASHED_BY_USER]))
            for _ in range(rnd.randrange(0, 300))]
    idx = dix.StoredIndex.build(rows, T0, 0)
    by: dict[int, list] = {}
    for r in rows:
        by.setdefault(r[0], []).append(r)
    ref = {i: list(rs[0]) for i, rs in by.items() if len(rs) == 1}
    shared = {i for i, rs in by.items() if len(rs) > 1}

    def check() -> None:
        assert list(idx.iids) == sorted(ref)
        assert idx.shared == shared
        assert [idx.keys[idx.pos(i)] for i in sorted(ref)] == [ref[i][1] for i in sorted(ref)]
        assert [idx.flags[idx.pos(i)] for i in sorted(ref)] == [ref[i][4] for i in sorted(ref)]
        assert idx.live_count == sum(1 for r in ref.values() if r[4] == dix.LIVE)
        for i in shared:
            assert idx.row(i) is None and idx.flag(i) is None

    check()
    for _ in range(200):
        iid = rnd.randrange(1, 140)
        if rnd.random() < 0.7:
            key = ref[iid][1] if iid in ref and rnd.random() < 0.6 else f"n{rnd.randrange(0, 50)}"
            c, m = rnd.randrange(0, 10**12), rnd.randrange(0, 10**12)
            idx.add(iid, key, c, m)
            if iid in shared:
                pass
            elif iid in ref and ref[iid][1] != key:
                shared.add(iid)
                del ref[iid]
            elif iid in ref:
                ref[iid][2:5] = [c, m, dix.LIVE]
            else:
                ref[iid] = [iid, key, c, m, dix.LIVE]
        else:
            flag = rnd.choice([dix.LIVE, dix.TRASHED_BY_CONNECTOR, dix.TRASHED_BY_USER])
            idx.mark(iid, flag)
            if iid in ref:
                ref[iid][4] = flag
        check()
