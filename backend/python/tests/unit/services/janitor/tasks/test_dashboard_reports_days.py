"""The daily clean-up of dashboards' reports over histories drawn at random: days on which sources are lost and come back, reports
are made, break off, are shared and unshared, kinds of things vanish, an older copy of the graph is put back, and runs are dry, fail
or stop half-way. What may go is said by rules written down here and not taken from the task.

A failure names the history's seed: ``DASHBOARD_SEED=<it> DASHBOARD_WORLDS=1`` repeats it alone. Each night runs more (unit-test.yml).
"""

from __future__ import annotations

import copy
import json
import os
import random
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest

from tests.unit.services.janitor.support import DAY
from tests.unit.services.janitor.tasks.test_dashboard_reports import (  # noqa: F401 - the first is a fixture
    REMOVED,
    REPORT,
    Files,
    Graph,
    Janitor,
    _on_a_store_it_removes_on,
)

HOUR = 3_600_000
SEED, RUNS = int(os.environ.get("DASHBOARD_SEED", "884300000")), int(os.environ.get("DASHBOARD_WORLDS", "200"))
BATCHES = 4
PLACES = ("records", "recordGroups", "apps")
KINDS = ("reports", "files")
FAILS = ("get_nodes_by_field_in", "links", "the record of a file", "who was given it", "look up records", "look up apps",
         "get_documents_paginated", "org-a")


def given(g: Graph, rec: str) -> bool:
    return any(c == "permission" and to == f"records/{rec}" for c, _, to in g.edges)


def gone(g: Graph, files: dict[str, int]) -> dict[str, dict[str, set[str]]]:
    """What must go, and why, by the two promises: nobody can open it, or a source of it is not there."""
    out: dict[str, dict[str, set[str]]] = {"reports": {}, "files": {}}
    for k, d in g.docs.get("artifacts", {}).items():
        if d["artifactType"] != REPORT or d["lifecycleStatus"] == REMOVED:
            continue
        e = json.loads(d["provenance"])[0]
        why = {s for s in (e["sourceRecordIds"] or e["namedRecordIds"]) if not any(s in g.docs.get(p, {}) for p in PLACES)}
        if not given(g, k):
            why.add("nobody")
        if why:
            out["reports"][k] = why
    for f in files:
        by = [r for r, d in g.docs.get("records", {}).items() if d.get("externalRecordId") == f]
        if not by:
            out["files"][f] = {"no name"}
        elif not any(r in g.docs.get("artifacts", {}) or given(g, r) for r in by):
            out["files"][f] = set(by)
    return out


def kinds_there(g: Graph) -> bool:
    """Whether the graph holds something of each kind. An organisation with nothing but collections has no containers."""
    reports = [k for k, d in g.docs.get("artifacts", {}).items() if d["artifactType"] == REPORT]
    collections = all(a.get("type") == "KB" for a in g.docs.get("apps", {}).values()) and not any(
        d.get("origin") == "CONNECTOR" for d in g.docs.get("records", {}).values())
    return bool(reports and any(r in g.docs.get("records", {}) for r in reports) and (g.docs.get("recordGroups") or collections)
                and g.docs.get("apps")
                and g.docs.get("users") and any(d.get("recordType") != "ARTIFACT" for d in g.docs["records"].values())
                and any(c == "permission" and to.startswith("records/") for c, _, to in g.edges))


def world(rng: random.Random) -> tuple[Graph, Files]:
    g = Graph()
    g.put("users", "u", orgId="org-a")
    g.put("records", "other", orgId="org-a", recordType="FILE")
    g.link("permission", "users/ada", "records/other")
    for i in range(6):
        g.put("records", f"s{i}", orgId="org-a")
    for i in range(2):
        g.put("recordGroups", f"c{i}", orgId="org-a")
        g.put("apps", f"a{i}", orgId="org-a")
        g.link("permission", "users/ada", f"recordGroups/c{i}")
    files = Files({"org-a": {}}, page=rng.choice((3, 100)))
    n = rng.choice((1, 2, 3, 12, 30, 45))
    for i in range(n):
        g.report(f"r{i:02}", rng.sample(["s0", "s1", "s2", "c0", "a0"], rng.randint(1, 3)) + ([f"s{rng.randint(3, 5)}"] if rng.random() < 0.08 else []), named=rng.random() < 0.3)
        files.files["org-a"][f"file-r{i:02}"] = 0
    if rng.random() < 0.2:      # nothing but collections, or one that lost its containers
        g.docs["recordGroups"] = {}
        for app in g.docs["apps"].values():
            app["type"] = "KB"
        g.docs["records"]["other"]["origin"] = rng.choice(("UPLOAD", "CONNECTOR"))
    return g, files


def something_happens(rng: Any, g: Graph, files: Files, days: int, kept: dict[str, Any]) -> str:  # noqa: ANN401
    what = rng.choice(("lose", "lose", "back", "unshare", "share", "file", "break", "make", "kind", "kinds back", "older copy", "right copy", "nothing", "nothing", "nothing"))
    if what == "lose":
        g.docs["records"].pop(f"s{rng.randint(3, 5)}", None)
    elif what == "back":
        for i in range(6):
            if "records" not in kept:
                g.put("records", f"s{i}", orgId="org-a")
    elif what in ("unshare", "share") and g.docs.get("artifacts"):
        r = rng.choice(sorted(g.docs["artifacts"]))
        g.edges = [e for e in g.edges if e[2] != f"records/{r}"]
        if what == "share":
            g.link("permission", rng.choice(("users/bob", "teams/t", "organizations/org-a", "groups/g")), f"records/{r}")
    elif what == "file":
        files.files["org-a"][f"lost-{days}"] = 0
    elif what in ("break", "make"):
        written = ("records", "artifacts", "permission")[:3 if what == "make" else rng.randint(0, 2)]
        if "artifacts" not in kept and "records" not in kept and "permission" not in kept:
            g.report(f"n{days}", ["s0", "c0"], written=written)
            files.files["org-a"][f"file-n{days}"] = 0
    elif what == "kind" and not kept:
        k = rng.choice(("artifacts", "records", "recordGroups", "apps", "permission", "users"))
        if k == "permission":
            kept[k], g.edges = g.edges, [e for e in g.edges if e[0] != k]
        else:
            kept[k], g.docs[k] = g.docs[k], {}
    elif what == "kinds back":
        for k, v in list(kept.items()):
            if k == "permission":
                g.edges = v
            elif k != "copy":
                g.docs[k] = v
        kept.clear()
    elif what == "older copy" and not kept:
        kept["copy"] = (copy.deepcopy(g.docs), list(g.edges))
        old = [k for k in g.docs["artifacts"] if k.startswith("n")] + rng.sample(sorted(g.docs["artifacts"]), min(1, len(g.docs["artifacts"])))
        for k in old:
            g.docs["artifacts"].pop(k, None)
            g.docs["records"].pop(k, None)
        g.edges = [e for e in g.edges if e[2].partition("/")[2] not in old]
    elif what == "right copy" and "copy" in kept:
        docs, edges = kept.pop("copy")
        for k, d in docs["artifacts"].items():     # what was erased meanwhile stays erased
            if g.docs["artifacts"].get(k, d)["lifecycleStatus"] == REMOVED:
                d["lifecycleStatus"] = REMOVED
        g.docs, g.edges = docs, edges
    return what


async def one_history(seed: int, seen: Counter[str]) -> None:
    rng = random.Random(seed)
    g, files = world(rng)
    j, kept, story, looks = Janitor(g, files), {}, [], {"reports": {}, "files": {}}
    end, last_dry = rng.randint(6, 14), False
    for day in range(end + 4):
        calm = day >= end
        if calm and kept:
            back = "right copy" if "copy" in kept else "kinds back"
            something_happens(SimpleNamespace(choice=lambda _, back=back: back), g, files, day, kept)
        if not calm:
            story += [(day, something_happens(rng, g, files, day, kept)) for _ in range(rng.randint(0, 3))]
        dry = not calm and rng.random() < 0.25
        broken = rng.choice(FAILS) if not calm and rng.random() < 0.25 else None
        break_at, pause_at, pause = rng.randint(0, 12), rng.randint(0, 12), rng.choice((0, 0, HOUR, 11 * HOUR, 13 * HOUR, 30 * HOUR))
        event_at = rng.randint(0, 12) if not calm and rng.random() < 0.3 else None
        steps, fresh, today = 0, True, {"reports": set(), "files": set()}
        unread: set[str] = set()      # the kinds whose look failed today
        fresh_real, fewest = last_dry, {"reports": 10**9, "files": 10**9}
        if last_dry and not dry:      # what dry days saw does not count
            looks = {"reports": {}, "files": {}}
        while True:
            g.fail_on = {broken} if broken and steps == break_at else set()
            files.fail_on = {"org-a"} if broken == "org-a" and steps == break_at else set()
            if steps == pause_at and not calm:
                j.now += pause
            if steps == event_at:
                story.append((day, steps, something_happens(rng, g, files, day * 100 + 50, kept)))
            now_gone = gone(g, files.files["org-a"])
            fewest = {k: min(fewest[k], len(now_gone[k])) for k in fewest}      # one that is gone only after its page was read is not in the look
            total = {"reports": sum(1 for d in g.docs.get("artifacts", {}).values() if d["artifactType"] == REPORT and d["lifecycleStatus"] != REMOVED),
                     "files": len(files.files["org-a"])}
            before_a = {k: d["lifecycleStatus"] for k, d in g.docs.get("artifacts", {}).items()}
            before_f = set(files.files["org-a"])
            owner = {d["externalRecordId"]: r for r, d in g.docs.get("records", {}).items() if d.get("externalRecordId")}
            whole_kinds = kinds_there(g)
            first = {k: dict(v) for k, v in looks.items()}
            # After a long pause the task begins again with a look, whatever it was at.
            looking = not str(j.kept.get("phase")).startswith("take") or (steps == pause_at and not calm and pause > 12 * HOUR)
            try:
                r = await j.batch(dry_run=dry)
            except Exception:
                assert g.fail_on
                seen["broken"] += 1
                break
            last_dry = dry
            seen["broken"] += bool(r.failed)
            if r.failed and looking:
                unread.add("reports" if j.kept.get("phase") == "files" else "files")
            took = {("reports", k) for k, s in before_a.items() if g.docs.get("artifacts", {}).get(k, {}).get("lifecycleStatus") != s}
            took |= {("files", f) for f in before_f - set(files.files["org-a"])}
            took = {(k, i) for k, i in took if not (k == "files" and ("reports", owner.get(i)) in took)}
            seen["removed"] += len(took)
            for kind, i in took:
                where = (seed, day, steps, kind, i, now_gone[kind].get(i), first[kind].get(i), story)
                assert not dry, ("a dry run took something", where)
                assert i in now_gone[kind], ("somebody can open it", where)
                assert whole_kinds, ("a kind is not there", where)
                assert i in first[kind] and j.now - first[kind][i] >= DAY, ("not two sightings a day apart", where)
                seen["content" if kind == "reports" and i in g.docs["artifacts"] else "whole report" if kind == "reports" else "file"] += 1
            if took and r.deleted:
                for kind in {k for k, _ in took}:
                    n = fewest[kind]
                    assert n <= 2 or n <= 0.10 * max(total[kind], looks.get("total", {}).get(kind, 0)), ("a large share went", seed, day, n, total[kind], story)
            if fresh or steps == event_at or steps == pause_at:
                looks["total"] = total
                for kind in ("reports", "files"):
                    looks[kind] |= {i: looks[kind].get(i, j.now) for i in now_gone[kind]}
                fresh = False
            seen["first real day"] += bool(fresh_real and not dry and steps == 0)
            if dry and r.deleted:
                seen["dry"] += 1
            today = {k: today[k] | set(now_gone[k]) for k in today}
            steps += 1
            if not r.more:      # whole between two looks is seen by nobody: only what was whole all day, and looked at, is forgotten
                looks |= {k: {i: first for i, first in looks[k].items() if i in today[k]} for k in today if k not in unread}
                break
            assert steps < 500
        g.fail_on, files.fail_on = set(), set()
        j.now += DAY
    left, total = gone(g, files.files["org-a"]), {"reports": sum(1 for d in g.docs["artifacts"].values() if d["artifactType"] == REPORT and d["lifecycleStatus"] != REMOVED), "files": len(files.files["org-a"])}
    if not kinds_there(g):
        seen["held by a kind"] += 1
        return
    for kind in ("reports", "files"):
        if left[kind]:
            assert len(left[kind]) > 2 and len(left[kind]) > 0.10 * total[kind], ("left behind", seed, kind, left[kind], total, story)
            seen["held by share"] += 1
        else:
            seen["finished"] += 1


def test_one_history_is_the_one_that_was_named() -> None:
    assert [seed for batch in range(BATCHES) for seed in seeds(batch, 1)] == [SEED]


def seeds(batch: int, runs: int) -> range:
    return range(SEED + batch, SEED + runs, BATCHES)


@pytest.mark.timeout(1800)
@pytest.mark.parametrize("batch", range(BATCHES))
async def test_nothing_goes_that_the_rules_do_not_let_go_and_all_else_does(batch: int) -> None:
    seen: Counter[str] = Counter()
    for seed in seeds(batch, RUNS):
        await one_history(seed, seen)
    wanted = ("content", "whole report", "file", "finished", "held by share", "held by a kind", "dry", "broken")
    assert RUNS < 200 or all(seen[what] for what in wanted), seen
