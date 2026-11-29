# ruff: noqa: ANN201, ANN202, ANN204, C408, C420, PERF401, PLW0127, RET504
# The model checker is written as compact transitions and closures; style rules for ordinary code do not apply.
"""Model of the design revision 1: copy-side 'owed' markers per enrichment stage, settled from the
(vrid, rev) stage state, not from the twin. Exhaustive (explicit interleavings) and random modes.

This is a second model, kept apart from the the design review's (the duplicate-copy enrichment-review-r1-probes/). It adds what that
one leaves out: the entities stage, the promotion writer, twin delete / reindex while it is still
classifying, a STALE classify that must be redriven for the copies, and the at-least-once
rules of the real handlers.

Processes (each step is one store write or read; a crash stops a process after any step):
  A_i  attach copy i to an indexed twin (events.py _attach_to_finished_twin):
       a1 read stage states (pending?)  a2 copy twin edges that exist  a3 write vrid
       a4 final write: COMPLETED + extraction NOT_STARTED + owed markers for both stages  [one write]
       a5/a6 inline settle of copy i, write then clear (fast path only; correctness must not need it)
       redelivery: a COMPLETED copy is acked (events.py:2027-2031); otherwise A restarts at a1.
  P    promote parked copies when the twin's indexing ends (update_queued_duplicates_status):
       p1 read stage states   p2 one SET over every parked copy: COMPLETED + vrid + NS/outcome + owed
       p3 inline settle of the promoted copies.  Redelivery: re-runs p1..p3 (SET only matches QUEUED).
  B_s  stage s in {cls, ent} for (vrid, rev), bound to the twin:
       b1 run + settle the state: C(output) if a bound record is live on rev, else X (STALE ->
          SKIPPED/SUPERSEDED, no output, worker.py:463-465); the bound twin gets its output
       b2 hook: snapshot copies whose owed_s is set     b3 write outputs to them   b4 clear their markers
       redelivery after b1: ignored, the state is settled (worker.py:294-297), so the hook is NOT re-run.
  L    lifecycle event at any point: twin deleted, or twin moved to a new revision.
  SWEEP after quiescence (level-triggered, repeated): for each copy with owed_s set:
       state C/K/F -> settle; X or missing with no live bound record -> redrive s bound to the owed
       copies (runs b1 for them, then settles); Q -> leave.
settle(copy, s): w1 write the output from the STATE (taxonomy/mentions; idempotent upsert),
       w2 CAS {extraction outcome (cls), owed_s=false} fenced on rev and owed_s==true.

Invariant at quiescence, per copy: COMPLETED with vrid; no owed marker left; extraction is the
revision's final classify outcome (C or K), never Q/IP; taxonomy present iff the classify output
exists; mentions present iff the entities output exists.
"""
import time  # noqa: F401

VARIANTS = [
    "REVISED",
    "M_MARKER_SEPARATE_WRITE",   # owed marker written after the COMPLETED write, not in it
    "M_SETTLE_FROM_TWIN",        # settle copies the twin's edges instead of the state output
    "M_NO_STALE_REDRIVE",        # a STALE/missing state clears the marker without an outcome
    "M_CLASSIFY_ONLY",           # no entities marker / settle
    "M_NO_SWEEP",                # no level-triggered sweep
    "M_CLEAR_BEFORE_WRITE",      # settle clears the marker before writing the output
    "M_CLEAR_REREADS_STATE",     # settle's clear re-reads the state instead of using what the write saw
]


class World:
    def __init__(self, variant, kinds, lifecycle):
        self.v = variant
        self.lifecycle = lifecycle          # None | 'delete' | 'reindex'
        self.twin_live = True               # live and on rev
        self.twin = {"tax": False, "ment": False, "ext": "Q"}
        # stage state for (vrid, rev): Q (claimed/in flight), C (output kept), X (stale, no output)
        self.S = {"cls": "Q", "ent": "Q"}
        self.out = {"cls": False, "ent": False}
        self.copies = [dict(kind=k, st=("QUEUED" if k == "P" else "NEW"), vrid=False, tax=False,
                            ment=False, ext=None, owed={"cls": False, "ent": False}) for k in kinds]
        self.redrives = []                  # stages redriven for owed copies
        self.settle_steps = 0               # cost: settle writes per copy and stage

    def pending(self):
        # r1 rule: a copy is born owing every enrichment stage; settle clears what the state can give
        return {s: True for s in ("cls", "ent")}

    def outcome(self):
        return "C" if self.S["cls"] == "C" else None

    def marks(self, pend):
        m = {"cls": pend["cls"], "ent": pend["ent"]}
        if self.v == "M_CLASSIFY_ONLY":
            m["ent"] = False
        return m

    # settle copy i for stage s, split into two steps for interleaving/crash purposes
    def settle_steps_for(self, i, s):
        # One settle reads the state once; the clear acts on the state the write saw. (A first
        # version of this model re-read the state at the clear: a stage that completed between the
        # two steps then had its marker cleared without its output written. Kept as a rule for TC-5r.)
        seen = {}

        def w_write():
            c = self.copies[i]
            seen["st"] = self.S[s]
            if not c["owed"][s] or c["st"] != "C":
                return
            self.settle_steps += 1
            if self.v == "M_SETTLE_FROM_TWIN":
                has = self.twin_live and self.twin["tax" if s == "cls" else "ment"]
            else:
                has = self.S[s] == "C" and self.out[s]
            if has:
                c["tax" if s == "cls" else "ment"] = True

        def w_clear():
            c = self.copies[i]
            if not c["owed"][s] or c["st"] != "C" or "st" not in seen:
                return
            st = seen["st"] if self.v != "M_CLEAR_REREADS_STATE" else self.S[s]
            if st == "C":
                if s == "cls":
                    c["ext"] = "C"
                c["owed"][s] = False
            elif st == "X" or st is None:
                if self.v == "M_NO_STALE_REDRIVE":
                    c["owed"][s] = False
                # otherwise left owed: the sweep redrives the stage for the copy
        steps = [w_write, w_clear]
        if self.v == "M_CLEAR_BEFORE_WRITE":
            def w_clear_first():
                c = self.copies[i]
                seen["st"] = self.S[s]
                if c["owed"][s] and c["st"] == "C" and self.S[s] == "C":
                    if s == "cls":
                        c["ext"] = "C"
                    c["owed"][s] = False
                    c["_must_write"] = c.get("_must_write", set()) | {s}

            def w_write_after():
                c = self.copies[i]
                if s in c.get("_must_write", set()):
                    self.settle_steps += 1
                    if self.S[s] == "C" and self.out[s]:
                        c["tax" if s == "cls" else "ment"] = True
                    c["_must_write"].discard(s)
            steps = [w_clear_first, w_write_after]
        return steps

    def settle_all_now(self, i):
        for s in ("cls", "ent"):
            for f in self.settle_steps_for(i, s):
                f()

    # ---- processes as lists of step closures (rebuilt on redelivery) ----
    def proc_A(self, i):
        loc = {}
        c = self.copies[i]

        def a1():
            c["st"] = "IP"
            loc["pend"] = self.pending()

        def a2():
            if self.twin_live and self.twin["tax"]:
                c["tax"] = True
            if self.twin_live and self.twin["ment"]:
                c["ment"] = True

        def a3():
            c["vrid"] = True

        def a4():
            c["st"] = "C"
            c["ext"] = "NS" if loc["pend"]["cls"] else self.outcome_or_ns()
            if self.v != "M_MARKER_SEPARATE_WRITE":
                c["owed"] = self.marks(loc["pend"])

        def a4b():
            c["owed"] = self.marks(loc["pend"])

        def a5():
            loc["pairs"] = [self.settle_steps_for(i, s) for s in ("cls", "ent")]
            for pair in loc["pairs"]:
                pair[0]()

        def a6():
            for pair in loc["pairs"]:
                pair[1]()
        steps = [a1, a2, a3, a4] + ([a4b] if self.v == "M_MARKER_SEPARATE_WRITE" else []) + [a5, a6]
        return steps

    def outcome_or_ns(self):
        # the stage ended before a1 read it: the copy takes the outcome; STALE gives no outcome
        return "C" if self.S["cls"] == "C" else "NS"

    def proc_P(self):
        loc = {}
        parked = [i for i, c in enumerate(self.copies) if c["kind"] == "P"]

        def p1():
            loc["pend"] = self.pending()

        def p2():
            for i in parked:
                c = self.copies[i]
                if c["st"] == "QUEUED":
                    c.update(st="C", vrid=True, ext="NS" if loc["pend"]["cls"] else self.outcome_or_ns())
                    c["owed"] = self.marks(loc["pend"])
                    # a promotion of a final twin copies its edges in the reconcile right after
                    if not loc["pend"]["cls"] and self.twin_live and self.twin["tax"]:
                        c["tax"] = True
                    if not loc["pend"]["ent"] and self.twin_live and self.twin["ment"]:
                        c["ment"] = True

        def p3():
            for i in parked:
                self.settle_all_now(i)
        return [p1, p2, p3]

    def proc_B(self, s, bound_copies=None):
        loc = {}

        def b1():
            if self.S[s] != "Q" and bound_copies is None:
                return
            if bound_copies is None:
                if self.twin_live:
                    self.S[s] = "C"
                    self.out[s] = True
                    self.twin["tax" if s == "cls" else "ment"] = True
                    if s == "cls":
                        self.twin["ext"] = "C"
                else:
                    self.S[s] = "X"
            else:
                live = [i for i in bound_copies if self.copies[i]["st"] == "C"]
                if live:
                    self.S[s] = "C"
                    self.out[s] = True
                    for i in live:   # bound records get the output from the stage itself
                        self.copies[i]["tax" if s == "cls" else "ment"] = True

        def b2():
            loc["snap"] = [i for i, c in enumerate(self.copies) if c["owed"][s] and c["st"] == "C"]

        def b3():
            loc["pairs"] = [self.settle_steps_for(i, s) for i in loc.get("snap", [])]
            for pair in loc["pairs"]:
                pair[0]()

        def b4():
            for pair in loc.get("pairs", []):
                pair[1]()
        return [b1, b2, b3, b4]

    def proc_L(self):
        def l1():
            if self.lifecycle in ("delete", "reindex"):
                self.twin_live = False
        return [l1]

    def sweep(self):
        if self.v == "M_NO_SWEEP":
            return
        for _ in range(4):
            for s in ("cls", "ent"):
                owed = [i for i, c in enumerate(self.copies) if c["owed"][s] and c["st"] == "C"]
                if not owed:
                    continue
                if self.S[s] in ("X", None):
                    if self.v == "M_NO_STALE_REDRIVE":
                        for i in owed:
                            self.copies[i]["owed"][s] = False
                        continue
                    self.redrives.append(s)
                    for f in self.proc_B(s, bound_copies=owed):
                        f()
                for i in owed:
                    for f in self.settle_steps_for(i, s):
                        f()

    def check(self):
        bad = 0
        for c in self.copies:
            ok = c["st"] == "C" and c["vrid"] and not any(c["owed"].values()) and c["ext"] in ("C",)
            ok = ok and c["tax"] == self.out["cls"] and c["ment"] == self.out["ent"]
            if self.v == "M_CLASSIFY_ONLY":
                ok = ok  # still judged on mentions: the variant must fail
            bad += not ok
        return bad


def run_schedule(variant, kinds, lifecycle, procs_order, schedule, crash):
    """procs_order: list of process names; schedule: sequence of indices into procs_order;
    crash: dict name -> stop after this many steps (None = no crash)."""
    w = World(variant, kinds, lifecycle)
    builders = {}
    for name in procs_order:
        if name.startswith("A"):
            builders[name] = (lambda i=int(name[1:]): w.proc_A(i))
        elif name == "P":
            builders[name] = w.proc_P
        elif name in ("Bcls", "Bent"):
            builders[name] = (lambda s=name[1:]: w.proc_B(s))
        elif name == "L":
            builders[name] = w.proc_L
    steps = {n: builders[n]() for n in procs_order}
    limit = {n: (crash.get(n) if crash.get(n) is not None else len(steps[n])) for n in procs_order}
    pos = {n: 0 for n in procs_order}
    for k in schedule:
        n = procs_order[k]
        if pos[n] < limit[n]:
            steps[n][pos[n]]()
            pos[n] += 1
    for n in procs_order:
        while pos[n] < limit[n]:
            steps[n][pos[n]]()
            pos[n] += 1
    # redelivery
    for n in procs_order:
        if crash.get(n) is None:
            continue
        if n.startswith("A"):
            i = int(n[1:])
            if w.copies[i]["st"] != "C":
                for f in w.proc_A(i):
                    f()
        elif n == "P":
            for f in w.proc_P():
                f()
        elif n.startswith("B"):
            s = n[1:]
            if crash[n] == 0 or w.S[s] == "Q":     # crashed before b1 settled the state
                for f in w.proc_B(s):
                    f()
            # after b1: the delivery is ignored (state settled), hook not re-run
    # A stage outside this suite's interleaving still runs eventually (with its hook), as the stage
    # runtime guarantees for a claimed state; it is not what the suite is testing.
    for s in ("cls", "ent"):
        if w.S[s] == "Q":
            for f in w.proc_B(s):
                f()
    w.sweep()
    return w.check(), w


def multiset_perms(counts):
    total = sum(counts)
    def rec(remaining, prefix):
        if len(prefix) == total:
            yield tuple(prefix)
            return
        for k, r in enumerate(remaining):
            if r:
                remaining[k] -= 1
                prefix.append(k)
                yield from rec(remaining, prefix)
                prefix.pop()
                remaining[k] += 1
    yield from rec(list(counts), [])


def exhaustive(variant, suite, stride=1):
    seen = 0
    total = bad = 0
    example = None
    for kinds, order, lengths, crashers, lifecycles in suite:
        for lifecycle in lifecycles:
            crash_options = [dict()]
            for n in crashers:
                for at in range(0, lengths[order.index(n)]):
                    crash_options.append({n: at})
            for sched in multiset_perms([lengths[order.index(n)] for n in order]):
                for crash in crash_options:
                    seen += 1
                    if seen % stride:
                        continue
                    k, w = run_schedule(variant, kinds, lifecycle, order, sched, crash)
                    total += 1
                    if k:
                        bad += 1
                        if example is None:
                            example = (order, "".join(order[x][0] if not order[x].startswith("B") else order[x][1] for x in sched), lifecycle, crash,
                                       [{kk: c[kk] for kk in ("st", "ext", "tax", "ment", "owed")} for c in w.copies], dict(w.S))
    return total, bad, example


def suite_for(variant):
    a_len = 7 if variant == "M_MARKER_SEPARATE_WRITE" else 6
    ALL = (None, "delete", "reindex")
    # (copy kinds, process order, step counts, processes that may crash, lifecycle events)
    return [
        (["A"], ["A0", "Bcls", "L"], [a_len, 4, 1], ["A0", "Bcls"], ALL),
        (["A"], ["A0", "Bent", "L"], [a_len, 4, 1], ["A0", "Bent"], ALL),
        (["A"], ["A0", "Bcls", "Bent"], [a_len, 4, 4], ["A0"], (None,)),
        (["P"], ["P", "Bcls", "Bent", "L"], [3, 4, 4, 1], ["P", "Bcls"], ALL),
        (["A", "P"], ["A0", "P", "Bcls"], [a_len, 3, 4], ["A0", "P"], (None,)),
    ]


def random_worlds(variant, rng, n_worlds):
    lost_worlds = lost = 0
    cost_ok = True
    for _ in range(n_worlds):
        n = rng.randint(1, 8)
        kinds = [rng.choice("AP") for _ in range(n)]
        lifecycle = rng.choice([None, None, "delete", "reindex"])
        w = World(variant, kinds, lifecycle)
        procs = {}
        for i, k in enumerate(kinds):
            if k == "A":
                procs[("A", i)] = iter(w.proc_A(i))
        if "P" in kinds:
            procs[("P", 0)] = iter(w.proc_P())
        procs[("B", "cls")] = iter(w.proc_B("cls"))
        procs[("B", "ent")] = iter(w.proc_B("ent"))
        procs[("L", 0)] = iter(w.proc_L())
        gen = 0
        while procs:
            key = rng.choice(list(procs))
            if rng.random() < 0.05 and key[0] != "L":
                # crash: the rest of this delivery is lost; redeliver under the handler's rules
                del procs[key]
                gen += 1
                kind, ident = key[0][0], key[1]
                if kind == "A" and w.copies[ident]["st"] != "C":
                    procs[("A%d" % gen, ident)] = iter(w.proc_A(ident))
                elif kind == "P":
                    procs[("P%d" % gen, 0)] = iter(w.proc_P())
                elif kind == "B" and w.S[ident] == "Q":
                    procs[("B%d" % gen, ident)] = iter(w.proc_B(ident))
                continue
            try:
                f = next(procs[key])
                f()
            except StopIteration:
                del procs[key]
        w.sweep()
        k = w.check()
        lost += k
        lost_worlds += k > 0
        # cost bound: settle writes <= 2 stages x (copies) x (1 inline + 1 hook + sweep passes that act)
        if w.settle_steps > 2 * 2 * n * 3:
            cost_ok = False
    return lost_worlds, lost, cost_ok
