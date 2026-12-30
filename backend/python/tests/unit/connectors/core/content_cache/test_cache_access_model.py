"""``CacheAccess`` against a reference model: random account switches (A/B/C), repositories that are busy and free, crashes.

Reference model: every repository directory carries the set of accounts that fetched into it since the directory was made.
Over-admit: ``check(S)`` settles, or ``owns(X)`` is true, while a directory holds another account's fetch. A directory dropped
that only the checking account had filled is a needless loss and accepted (a crash between the drops and the stamp).
The caller does what ``GitSync`` does: it does not fetch into a repository the last check named busy, and not at all after a
check that raised. Seeds: a fixed list (two of them found failures in the design this replaced); ``QA_SEEDS`` (comma list) or
``QA_N`` (that many fresh seeds) override, and the seed is in the failure text.
"""
from __future__ import annotations

import os
import random
import shutil
from typing import TYPE_CHECKING

from app.connectors.core.base.content_cache import access as access_mod
from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.access import CacheAccess, access_stamp
from app.connectors.core.base.content_cache.types import RepoKey

if TYPE_CHECKING:
    from pathlib import Path

ACC = {"A": access_stamp("maya", ""), "B": access_stamp("rita", ""), "C": access_stamp("omar", "")}
NAMES = ["r1", "r2", "r3", "r4"]


class Crash(Exception):
    pass


def _seeds() -> list[int]:
    env = os.environ.get("QA_SEEDS")
    if env:
        return [int(s) for s in env.split(",")]
    if os.environ.get("QA_N"):
        return [int.from_bytes(os.urandom(4), "big") for _ in range(int(os.environ["QA_N"]))]
    return [1521810232, 2598097995, *range(150)]


def run_sequence(root: Path, seed: int, *, crashes: bool, steps: int = 40) -> tuple[list, list]:
    rng = random.Random(seed)
    keys = {n: RepoKey("o", "c", n) for n in NAMES}
    dirname = {layout.repo_dir(root, k).name: n for n, k in keys.items()}
    busy: set[str] = set()
    writers: dict[str, set[str]] = {}
    acc = CacheAccess(root)
    acc._in_use = lambda repo: dirname.get(repo.name) in busy  # type: ignore[method-assign]
    over, loss, trace = [], [], []
    cur = "A"
    blocked: set[str] | None = set()  # repositories the last check named busy; None: the last check raised, no git at all

    def present() -> set[str]:
        return {n for n in NAMES if layout.repo_dir(root, keys[n]).is_dir()}

    def do_check(who: str) -> None:
        nonlocal blocked
        before = {n: set(w) for n, w in writers.items()}
        real_rmtree, real_write = shutil.rmtree, CacheAccess._write
        crash_mode = rng.choice(["none", "none", "rmtree", "before_write", "after_write"]) if crashes else "none"
        budget = [rng.randint(0, 2)]

        def rmtree(p, *a, **k):  # noqa: ANN202
            if crash_mode == "rmtree":
                if budget[0] == 0:
                    raise Crash
                budget[0] -= 1
            return real_rmtree(p, *a, **k)

        def write(path, text, enc):  # noqa: ANN202
            if crash_mode == "before_write":
                raise Crash
            real_write(path, text, enc)
            if crash_mode == "after_write":
                raise Crash

        access_mod.shutil.rmtree = rmtree
        CacheAccess._write = staticmethod(write)
        try:
            v = acc.check("o", "c", ACC[who])
            blocked = {dirname[d] for d in v.busy if d in dirname}
        except Crash:
            v = None
            blocked = None
        finally:
            access_mod.shutil.rmtree = real_rmtree
            CacheAccess._write = staticmethod(real_write)
        now = present()
        for n in list(writers):
            if n not in now:
                if before[n] == {who} and crash_mode == "none":
                    loss.append((seed, len(trace), who, n))  # accepted
                del writers[n]
        trace.append(f"check({who})={v}{'' if crash_mode == 'none' else ' crash=' + crash_mode}")
        if v is not None and v.settled:
            over.extend((seed, len(trace), who, n, sorted(writers[n]), list(trace)) for n in now if writers.get(n, set()) - {who})

    do_check("A")
    for _ in range(steps):
        op = rng.random()
        if op < 0.2:
            cur = rng.choice("ABC")
            trace.append(f"switch {cur}")
            do_check(cur)
        elif op < 0.55:
            n = rng.choice(NAMES)
            if blocked is None or n in blocked:
                continue
            d = layout.repo_dir(root, keys[n]) / "content.git"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"obj-{cur}").write_text(cur)
            writers.setdefault(n, set()).add(cur)
            trace.append(f"fetch {cur} {n}{' (busy)' if n in busy else ''}")
        elif op < 0.75:
            n = rng.choice(NAMES)
            if n in busy:
                busy.discard(n)
                trace.append(f"free {n}")
            elif n in present():
                busy.add(n)
                trace.append(f"busy {n}")
        else:
            do_check(cur)
        for x in "ABC":
            if acc.owns("o", "c", ACC[x]):
                over.extend((seed, len(trace), f"owns({x})", n, sorted(writers[n]), list(trace)) for n in present() if writers.get(n, set()) - {x})
    return over, loss


def _run(tmp_path: Path, *, crashes: bool) -> tuple[list, list]:
    overs, losses = [], []
    for i, seed in enumerate(_seeds()):
        root = tmp_path / f"s{i}"
        found, lost = run_sequence(root, seed, crashes=crashes)
        overs += found
        losses += lost
    return overs, losses


def _fmt(o):  # noqa: ANN202
    seed, step, who, n, w, trace = o
    return f"seed={seed} step={step} {who} kept {n} writers={w}\n  " + "\n  ".join(trace[-14:])


def test_no_over_admit_with_repositories_busy_and_free(tmp_path: Path) -> None:
    overs, _losses = _run(tmp_path, crashes=False)
    assert not overs, _fmt(overs[0])


def test_no_over_admit_with_crashes(tmp_path: Path) -> None:
    overs, _losses = _run(tmp_path, crashes=True)
    assert not overs, _fmt(overs[0])
