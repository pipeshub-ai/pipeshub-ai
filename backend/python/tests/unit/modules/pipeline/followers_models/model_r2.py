# ruff: noqa: ANN201, ANN202, ANN204, C408, C420
# The model checker is written as compact transitions and closures; style rules for ordinary code do not apply.
"""Model of the design revision 2. It extends revised_model.py (r1) with what the design review found missing:

  * FAILED, then a later success of the same (vrid, rev): a FAILED outcome is written, the
    marker is kept and its due time removed, so only the revision's hook reaches it;
  * the copy's own revision change while it owes: that write removes both markers;
  * the sweep running concurrently with attaches, hooks and follower jobs (not only at quiescence);
  * follower jobs: the stage hook only publishes one job per (vrid, rev, stage), and the job settles the
    copies; follower jobs are delivered at least once;
  * STALE redrive bound to ONE representative copy; the other copies settle from the state;
  * settle from the stored resolution snapshot, with 0 resolver calls; a revision without a
    snapshot settles from the twin's edges while the twin is live, else resolves once and stores it.

Every step is one store write or read. A crash stops a process after any step and redelivers it
under the real rule:
  attach: a COMPLETED copy is acked, otherwise the attach restarts;
  stage job: before its settle it re-runs; after it, the delivery is ignored (the hook is not re-run);
  follower job and promotion: re-run (idempotent).

Invariants at quiescence:
  copy still on rev R0 and the final state of a stage is C ->
      outcome written (classify), output present, marker removed, due removed;
  final state F -> extraction F, marker kept, due removed (only the hook can reach it);
  a copy that moved to another revision -> no marker, and no R0 output written after it moved;
  resolver calls: 0 while a snapshot exists; <= 1 per revision without one.
"""
import time  # noqa: F401

STAGES = ("cls", "ent")

VARIANTS = [
    "REVISED",
    "M_FAILED_CLEARS",        # FAILED clears the marker (r1 behaviour)
    "M_NO_REV_CLEAR",         # a copy's revision change leaves its markers
    "M_UNFENCED_WRITE",       # settle writes the output without the copy's lease/revision check
    "M_RESOLVE_PER_COPY",     # every settle re-resolves the taxonomy
    "M_NO_SWEEP",
    "M_FOLLOWER_NO_REDRIVE",  # only the sweep redrives a superseded revision
    "M_FAILED_NO_DUE",        # FAILED keeps the marker but removes the due time (the design review's literal fix)
]


class World:
    def __init__(self, v, kinds, *, lifecycle=None, cls_fails_first=False, snapshot=True):
        self.v = v
        self.lifecycle = lifecycle
        self.twin_live = True
        self.S = {s: "Q" for s in STAGES}
        self.out = {s: False for s in STAGES}
        self.snapshot = snapshot
        self.cls_fails_first = cls_fails_first
        self.cls_runs = 0
        self.copies = [dict(kind=k, st=("QUEUED" if k == "P" else "NEW"), vrid=False, rev="R0",
                            tax=False, ment=False, ext=None,
                            owed={s: False for s in STAGES}, due={s: False for s in STAGES},
                            stale_write=False) for k in kinds]
        self.spawned = []          # (name, steps) published during the run: follower jobs, redrives
        self.resolver_calls = 0
        self.llm_calls = 0

    # ---- settle one copy for one stage: write (under lease + revision check), then fenced clear ----
    def settle_pair(self, i, s):
        seen = {}

        def write():
            c = self.copies[i]
            seen["st"] = self.S[s]
            # The real settle reads the row in the job's page and writes later. Unfenced, it trusts that
            # page: a copy that moved (and lost its markers) in between still gets the old output.
            if (not c["owed"][s] and self.v != "M_UNFENCED_WRITE") or c["st"] != "C":
                return
            on_rev = c["rev"] == "R0"
            if not on_rev and self.v != "M_UNFENCED_WRITE":
                return
            if self.S[s] == "C":
                if s == "cls":
                    if self.v == "M_RESOLVE_PER_COPY":
                        self.resolver_calls += 1
                    elif not self.snapshot:
                        if self.twin_live:
                            pass                      # copy the twin's resolved edges, no resolver
                        else:
                            self.resolver_calls += 1  # resolve once, store the snapshot
                            self.snapshot = True
                c["tax" if s == "cls" else "ment"] = True
                if not on_rev:
                    c["stale_write"] = True

        def clear():
            c = self.copies[i]
            if "st" not in seen or not c["owed"][s] or c["st"] != "C" or c["rev"] != "R0":
                return
            st = seen["st"]
            if st == "C":
                if s == "cls":
                    c["ext"] = "C"
                c["owed"][s] = False
                c["due"][s] = False
            elif st == "F":
                if s == "cls":
                    c["ext"] = "F"
                # kept, with a long due time (6 h, doubling to 7 d): outside the sweep's working set, yet
                # still level-triggered. A second run found that a due-less FAILED copy is lost when the
                # success's follower-job publish is lost (crash between the state settle and the publish).
                c["due"][s] = False if self.v == "M_FAILED_NO_DUE" else "long"
                if self.v == "M_FAILED_CLEARS":
                    c["owed"][s] = False
        return [write, clear]

    def follower_job(self, s, frozen=None):
        loc = {}

        def f1():
            if frozen is not None and self.v == "M_HOOK_NOT_SNAPSHOT":
                loc["snap"] = frozen
            else:
                loc["snap"] = [i for i, c in enumerate(self.copies)
                               if c["owed"][s] and c["st"] == "C" and c["rev"] == "R0"]

        def f2():
            if self.S[s] == "X":
                # superseded: the follower job redrives one representative, as the sweep does (a first
                # version left this to the sweep alone, which never sees FAILED-kept copies: 230/5000 lost)
                live = [i for i in loc["snap"] if self.copies[i]["owed"][s] and self.copies[i]["rev"] == "R0"]
                if live and self.v != "M_FOLLOWER_NO_REDRIVE":
                    self.spawned.append((f"R{s}", self.proc_B(s, representative=min(live))))
                loc["pairs"] = []
                return
            loc["pairs"] = [self.settle_pair(i, s) for i in loc["snap"]]
            for p in loc["pairs"]:
                p[0]()

        def f3():
            for p in loc.get("pairs", []):
                p[1]()
        return [f1, f2, f3]

    def publish_follower(self, s):
        frozen = [i for i, c in enumerate(self.copies) if c["owed"][s] and c["st"] == "C" and c["rev"] == "R0"]
        self.spawned.append((f"F{s}", self.follower_job(s, frozen)))

    def mark(self, c):
        for s in STAGES:
            c["owed"][s] = True
            c["due"][s] = "short"

    def proc_A(self, i):
        loc = {}
        c = self.copies[i]

        def a1():
            c["st"] = "IP"

        def a2():
            c["vrid"] = True

        def a3():
            c.update(st="C", ext="NS")
            if c["rev"] == "R0":
                self.mark(c)

        def a4():
            loc["pairs"] = [self.settle_pair(i, s) for s in STAGES]
            for p in loc["pairs"]:
                p[0]()

        def a5():
            for p in loc["pairs"]:
                p[1]()
        return [a1, a2, a3, a4, a5]

    def proc_P(self):
        parked = [i for i, c in enumerate(self.copies) if c["kind"] == "P"]

        def p1():
            pass

        def p2():
            for i in parked:
                c = self.copies[i]
                if c["st"] == "QUEUED":
                    c.update(st="C", vrid=True, ext="NS")
                    self.mark(c)

        def p3():
            for s in STAGES:
                self.publish_follower(s)
        return [p1, p2, p3]

    def proc_B(self, s, representative=None):
        """A stage run for (vrid, R0). Bound to the twin, or to one representative copy (a redrive)."""
        def b1():
            if representative is None and self.S[s] not in ("Q",):
                return
            if representative is not None and self.S[s] != "X":
                return          # redrive_for_followers claims only a superseded state (D12)
            if representative is None:
                live = self.twin_live
            else:
                c = self.copies[representative]
                live = c["st"] == "C" and c["rev"] == "R0"
            if not live:
                self.S[s] = "X"
                return
            self.llm_calls += 1
            if s == "cls":
                self.cls_runs += 1
                if self.cls_fails_first and self.cls_runs == 1:
                    self.S[s] = "F"
                    return
            self.S[s] = "C"
            self.out[s] = True
            if representative is not None:
                c = self.copies[representative]
                c["tax" if s == "cls" else "ment"] = True   # the bound record gets it from the run
            if s == "cls":
                self.snapshot = True

        def b2():
            self.publish_follower(s)
        return [b1, b2]

    def proc_rerun(self, s):
        """A later automatic re-run of a FAILED state (redrive_unchanged, pause-hold redrive)."""
        def r1():
            if self.S[s] != "F":
                return
            self.llm_calls += 1
            if self.twin_live:
                self.S[s] = "C"
                self.out[s] = True
                self.snapshot = True
            else:
                self.S[s] = "X"

        def r2():
            self.publish_follower(s)
        return [r1, r2]

    def proc_L(self):
        def l1():
            if self.lifecycle:
                self.twin_live = False
        return [l1]

    def proc_move(self, i):
        """The copy's own content changes (or it gets a new vrid) while it may owe."""
        def m1():
            c = self.copies[i]
            if c["st"] != "C":
                return
            c["rev"] = "R1"
            if self.v != "M_NO_REV_CLEAR":
                for s in STAGES:
                    c["owed"][s] = False
                    c["due"][s] = False
        return [m1]

    def sweep_steps(self, late=False):
        loc = {}
        due_now = ("short", "long") if late else ("short",)

        def w1():
            loc["snap"] = [(i, s) for i, c in enumerate(self.copies) for s in STAGES
                           if c["owed"][s] and c["due"][s] in due_now and c["st"] == "C"]

        def w2():
            todo = []
            for i, s in loc["snap"]:
                c = self.copies[i]
                # the settle reads the copy's row again: a marker removed since the page was read is gone
                if not (c["owed"][s] and c["due"][s] in due_now):
                    continue
                if c["rev"] != "R0":
                    # its new revision has no state here: a redrive would classify a record that may be
                    # deferred to first use; the model counts it as a wasted model call
                    self.llm_calls += 1
                    c["wasted"] = True
                    continue
                st = self.S[s]
                if st in ("C", "F"):
                    todo.append(self.settle_pair(i, s))
                elif st == "X":
                    live = [k for k, cc in enumerate(self.copies)
                            if cc["owed"][s] and cc["st"] == "C" and cc["rev"] == "R0"]
                    if live:
                        self.spawned.append((f"R{s}", self.proc_B(s, representative=min(live))))
            loc["pairs"] = todo
            for p in todo:
                p[0]()

        def w3():
            for p in loc.get("pairs", []):
                p[1]()
        return [w1, w2, w3]

    def drain(self, rng=None):
        """Run every published job, every stage still owed a run, and sweeps, to a fixed point."""
        for _ in range(12):
            while self.spawned:
                _, steps = self.spawned.pop(0)
                for f in steps:
                    f()
            for s in STAGES:
                if self.S[s] == "Q":
                    for f in self.proc_B(s):
                        f()
            if self.cls_fails_first and self.S["cls"] == "F":
                for f in self.proc_rerun("cls"):
                    f()
            if self.v != "M_NO_SWEEP":
                for f in self.sweep_steps(late=True):
                    f()
            if not self.spawned and all(self.S[s] != "Q" for s in STAGES):
                pass

    def check(self):
        bad = 0
        for c in self.copies:
            if c["st"] != "C" or not c["vrid"]:
                bad += 1
                continue
            if c["rev"] != "R0":
                ok = not any(c["owed"].values()) and not c["stale_write"] and not c.get("wasted")
            else:
                ok = c["ext"] in ("C", "F") or (c["ext"] == "NS" and False)
                for s in STAGES:
                    fin = self.S[s]
                    if fin == "C":
                        ok = ok and not c["owed"][s] and not c["due"][s] and c["tax" if s == "cls" else "ment"]
                        if s == "cls":
                            ok = ok and c["ext"] == "C"
                    elif fin == "F":
                        ok = ok and c["owed"][s] and c["due"][s] != "short"   # kept, out of the working set
                    else:
                        ok = False
            bad += not ok
        if self.resolver_calls > 1:      # more than one resolution for the revision
            bad += 1
        return bad


def run(v, spec, order, sched, crash):
    w = World(v, spec["kinds"], lifecycle=spec.get("lifecycle"), cls_fails_first=spec.get("fails", False),
              snapshot=spec.get("snapshot", True))
    build = {}
    for n in order:
        if n.startswith("A"):
            build[n] = (lambda i=int(n[1:]): w.proc_A(i))
        elif n == "P":
            build[n] = w.proc_P
        elif n in ("Bcls", "Bent"):
            build[n] = (lambda s=n[1:]: w.proc_B(s))
        elif n == "Rcls":
            build[n] = (lambda: w.proc_rerun("cls"))
        elif n == "L":
            build[n] = w.proc_L
        elif n.startswith("M"):
            build[n] = (lambda i=int(n[1:]): w.proc_move(i))
        elif n == "SW":
            build[n] = w.sweep_steps
    steps = {n: build[n]() for n in order}
    lim = {n: crash.get(n, len(steps[n])) for n in order}
    pos = {n: 0 for n in order}
    for k in sched:
        n = order[k]
        if pos[n] < lim[n]:
            steps[n][pos[n]]()
            pos[n] += 1
            # jobs published during the interleaving are delivered after it (random mode interleaves them)
    for n in order:
        while pos[n] < lim[n]:
            steps[n][pos[n]]()
            pos[n] += 1
    for n, at in crash.items():
        if n.startswith("A"):
            i = int(n[1:])
            if w.copies[i]["st"] != "C":
                for f in w.proc_A(i):
                    f()
        elif n in ("P", "SW"):
            for f in build[n]():
                f()
        elif n.startswith("B"):
            if at == 0:
                for f in w.proc_B(n[1:]):
                    f()
        elif n == "Rcls":
            if at == 0:          # crashed before the re-run settled: redelivered; after it: ignored
                for f in w.proc_rerun("cls"):
                    f()
    w.drain()
    return w.check(), w


def multiset_perms(counts):
    total = sum(counts)

    def rec(rem, pre):
        if len(pre) == total:
            yield tuple(pre)
            return
        for k, r in enumerate(rem):
            if r:
                rem[k] -= 1
                pre.append(k)
                yield from rec(rem, pre)
                pre.pop()
                rem[k] += 1
    yield from rec(list(counts), [])


SUITES = [
    # (name, spec, process order, step counts, crashable)
    ("FAILED then success + concurrent sweep", dict(kinds=["A"], fails=True),
     ["A0", "Bcls", "Rcls", "SW"], [5, 2, 2, 3], ["A0", "SW", "Rcls"]),
    ("copy changes revision while owing + sweep", dict(kinds=["A"]),
     ["A0", "M0", "Bcls", "SW"], [5, 1, 2, 3], ["A0"]),
    ("promotion + twin delete + entities", dict(kinds=["P"], lifecycle="delete"),
     ["P", "Bent", "L", "SW"], [3, 2, 1, 3], ["P", "Bent"]),
    ("attach + classify + twin reindex, no snapshot", dict(kinds=["A"], lifecycle="reindex", snapshot=False),
     ["A0", "Bcls", "L", "SW"], [5, 2, 1, 3], ["A0", "Bcls"]),
    ("two copies (attach + promotion), classify fails then succeeds", dict(kinds=["A", "P"], fails=True),
     ["A0", "P", "Bcls", "Rcls"], [5, 3, 2, 2], ["A0", "Rcls"]),
]


def exhaustive(v, stride=1):
    seen = 0
    total = bad = 0
    example = None
    for name, spec, order, lengths, crashable in SUITES:
        crashes = [dict()] + [{n: at} for n in crashable for at in range(lengths[order.index(n)])]
        for sched in multiset_perms(lengths):
            for crash in crashes:
                seen += 1
                if seen % stride:
                    continue
                k, w = run(v, spec, order, sched, crash)
                total += 1
                if k:
                    bad += 1
                    if example is None:
                        example = (name, "".join(order[x][0] for x in sched), crash,
                                   [{kk: c[kk] for kk in ("st", "rev", "ext", "owed", "due")} for c in w.copies], w.S)
    return total, bad, example


def random_world(v, rng):
    n = rng.randint(1, 8)
    kinds = [rng.choice("AP") for _ in range(n)]
    w = World(v, kinds, lifecycle=rng.choice([None, None, "delete", "reindex"]),
              cls_fails_first=rng.random() < 0.3, snapshot=rng.random() < 0.7)
    procs = {}
    gen = 0

    def add(name, ident, steps):
        nonlocal gen
        gen += 1
        procs[(name, ident, gen)] = iter(steps)

    for i, k in enumerate(kinds):
        if k == "A":
            add("A", i, w.proc_A(i))
        if rng.random() < 0.15:
            add("M", i, w.proc_move(i))
    if "P" in kinds:
        add("P", 0, w.proc_P())
    for s in STAGES:
        add("B", s, w.proc_B(s))
    add("L", 0, w.proc_L())
    if v != "M_NO_SWEEP":
        for k in range(rng.randint(1, 3)):
            add("SW", k, w.sweep_steps())
    if w.cls_fails_first:
        add("Rr", "cls", w.proc_rerun("cls"))
    while procs or w.spawned:
        while w.spawned:
            name, steps = w.spawned.pop(0)
            add(name, name[1:], steps)
        if not procs:
            continue
        key = rng.choice(list(procs))
        name, ident, _ = key
        if rng.random() < 0.05 and name not in ("L", "M"):
            del procs[key]
            if name == "A" and w.copies[ident]["st"] != "C":
                add("A", ident, w.proc_A(ident))
            elif name == "P":
                add("P", 0, w.proc_P())
            elif name == "B" and w.S[ident] == "Q":
                add("B", ident, w.proc_B(ident))
            elif name.startswith("F"):
                add(name, ident, w.follower_job(ident))
            elif name == "SW":
                add("SW", ident, w.sweep_steps())
            # a crashed redrive or re-run is found again by the sweep or the drain
            continue
        try:
            next(procs[key])()
        except StopIteration:
            del procs[key]
    w.drain()
    return w.check()
